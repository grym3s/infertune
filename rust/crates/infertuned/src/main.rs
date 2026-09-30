//! infertuned binary: a read-only JSON-RPC daemon over a Unix socket.
//!
//! Arguments:
//!   --socket <path>      Unix socket path (default: /run/tunerd/tunerd.sock)
//!   --sysfs-root <path>  sysfs root (default: /sys)
//!   --interval-secs <n>  telemetry push interval (default: 1)
//!
//! Read-only: never writes /sys, never opens /dev/dri/*.

use std::io::{BufRead, BufReader, Write};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::PathBuf;
use std::sync::OnceLock;
use std::thread;

use infertuned::{
    dispatch, is_awake, parse_request, response_line, telemetry_notification, DaemonCtx,
    MAX_REQUEST_BYTES,
};
use serde_json::Value;

/// The single daemon context, shared by all connection threads.
static CTX: OnceLock<DaemonCtx> = OnceLock::new();

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let mut socket = PathBuf::from("/run/tunerd/tunerd.sock");
    let mut sysfs_root = PathBuf::from("/sys");
    let mut interval = 1u64;
    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--socket" => {
                i += 1;
                socket = PathBuf::from(args.get(i).cloned().unwrap_or_default());
            }
            "--sysfs-root" => {
                i += 1;
                sysfs_root = PathBuf::from(args.get(i).cloned().unwrap_or_default());
            }
            "--interval-secs" => {
                i += 1;
                interval = args.get(i).and_then(|s| s.parse().ok()).unwrap_or(1);
            }
            _ => {}
        }
        i += 1;
    }

    let socket_path = socket.to_string_lossy().to_string();
    let _ = std::fs::remove_file(&socket);

    let mut ctx = DaemonCtx::new(socket_path.clone());
    ctx.discover(&sysfs_root);
    let _ = CTX.set(ctx);
    let ctx = CTX.get().expect("CTX not set");

    let listener = UnixListener::bind(&socket).unwrap_or_else(|e| {
        eprintln!("infertuned: bind {socket_path}: {e}");
        std::process::exit(1);
    });
    // Brief: socket must be 0600 (owner read/write only).
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(
            &socket,
            std::fs::Permissions::from_mode(0o600),
        );
    }
    eprintln!(
        "infertuned: listening on {socket_path} ({} gpus, sysfs={})",
        ctx.gpus.len(),
        sysfs_root.display()
    );

    // Serve connections; each also gets a telemetry pusher on a cloned stream.
    for stream in listener.incoming() {
        match stream {
            Ok(stream) => {
                let pusher_stream = match stream.try_clone() {
                    Ok(s) => s,
                    Err(e) => {
                        eprintln!("infertuned: try_clone: {e}");
                        continue;
                    }
                };
                thread::spawn(move || serve_conn(stream, ctx, interval));
                thread::spawn(move || telemetry_pusher(pusher_stream, ctx, interval));
            }
            Err(e) => eprintln!("infertuned: accept: {e}"),
        }
    }
}

/// Serve one connection: read newline-delimited JSON-RPC requests, write
/// responses.
fn serve_conn(
    mut stream: UnixStream,
    ctx: &DaemonCtx,
    _interval: u64,
) -> std::io::Result<()> {
    ctx.connections
        .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let mut reader = BufReader::new(stream.try_clone()?);
    let mut line = String::new();
    loop {
        line.clear();
        let n = reader.read_line(&mut line)?;
        if n == 0 {
            break; // EOF
        }
        let line = line.trim_end();
        if line.is_empty() {
            continue;
        }
        if line.len() > MAX_REQUEST_BYTES {
            write_line(
                &mut stream,
                &response_line(
                    &Value::Null,
                    Err((infertuned::ERR_PARSE_ERROR, "request too large".to_string())),
                ),
            )?;
            continue;
        }
        let (id, method, params) = match parse_request(line) {
            Ok(v) => v,
            Err((code, message)) => {
                write_line(
                    &mut stream,
                    &response_line(&Value::Null, Err((code, message))),
                )?;
                continue;
            }
        };
        let result = dispatch(ctx, &method, &params);
        // Notifications (no id) get no response.
        if !id.is_null() {
            write_line(&mut stream, &response_line(&id, result))?;
        }
    }
    Ok(())
}

/// Push telemetry notifications for all awake GPUs every `interval` seconds.
fn telemetry_pusher(mut stream: UnixStream, ctx: &DaemonCtx, interval: u64) {
    loop {
        thread::sleep(std::time::Duration::from_secs(interval));
        for rec in ctx.gpus.values() {
            if is_awake(&rec.pci_dir) {
                let _ = write_line(&mut stream, &telemetry_notification(rec));
            }
        }
    }
}

fn write_line(stream: &mut UnixStream, v: &Value) -> std::io::Result<()> {
    let mut bytes = serde_json::to_vec(v)
        .map_err(|e| std::io::Error::new(std::io::ErrorKind::Other, e))?;
    bytes.push(b'\n');
    stream.write_all(&bytes)
}
