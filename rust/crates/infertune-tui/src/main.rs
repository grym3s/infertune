//! InferTune live dashboard: one row per GPU, ~1s refresh. q quits.
//!
//! Read-only: discovers via /sys (never opens /dev/dri/*), draws a table.
use crossterm::{
    event::{self, Event, KeyCode},
    execute,
    terminal::{disable_raw_mode, enable_raw_mode, EnterAlternateScreen, LeaveAlternateScreen},
};
use infertune_amdgpu::{capabilities, discover, telemetry};
use infertune_core::{GpuInfo, Telemetry};
use ratatui::{
    backend::CrosstermBackend,
    layout::{Constraint, Rect},
    style::{Color, Modifier, Style},
    text::{Line, Span},
    widgets::{Block, Borders, Cell, Paragraph, Row, Table},
    Frame, Terminal,
};
use std::{error::Error, io, path::Path, time::Duration};

fn main() -> Result<(), Box<dyn Error>> {
    let sysfs = Path::new("/sys");
    let gpus = discover(sysfs);
    enable_raw_mode()?;
    let mut stdout = io::stdout();
    execute!(stdout, EnterAlternateScreen)?;
    let mut terminal = Terminal::new(CrosstermBackend::new(stdout))?;
    let res = run(&mut terminal, &gpus, sysfs);
    disable_raw_mode()?;
    execute!(terminal.backend_mut(), LeaveAlternateScreen)?;
    res
}

fn run(
    terminal: &mut Terminal<CrosstermBackend<io::Stdout>>,
    gpus: &[GpuInfo],
    sysfs: &Path,
) -> Result<(), Box<dyn Error>> {
    loop {
        terminal.draw(|f| draw(f, gpus, sysfs))?;
        if event::poll(Duration::from_millis(1000))? {
            if let Event::Key(k) = event::read()? {
                if k.code == KeyCode::Char('q') {
                    return Ok(());
                }
            }
        }
    }
}

/// Look up a labeled temp (millidegrees) by a prefix of its label.
fn temp_c(t: &Telemetry, prefix: &str) -> Option<f64> {
    t.temps
        .iter()
        .find(|(label, _)| label.to_lowercase().starts_with(prefix))
        .map(|(_, md)| *md as f64 / 1000.0)
}

fn draw(f: &mut Frame, gpus: &[GpuInfo], sysfs: &Path) {
    let area = f.area();
    let rows: Vec<Row> = gpus
        .iter()
        .map(|g| {
            let t = telemetry(g, sysfs);
            let c = capabilities(g, sysfs);
            let cell = |v: Option<f64>, unit: &str, warn: f64| {
                let s = match v {
                    Some(x) => format!("{x:.0}{unit}"),
                    None => "-".into(),
                };
                let hot = v.is_some_and(|x| x >= warn);
                Cell::from(s).style(Style::default().fg(if hot {
                    Color::Red
                } else {
                    Color::Green
                }))
            };
            let model = g
                .product_name
                .clone()
                .unwrap_or_else(|| format!("0x{:04x}", g.device_id));
            let kind = if g.is_igpu { "iGPU" } else { "dGPU" };
            let cap_str = c
                .power_cap_range
                .as_ref()
                .map(|(mn, mx, _)| format!("{}-{}W", mn / 1_000_000, mx / 1_000_000))
                .unwrap_or_else(|| "none".into());
            Row::new(vec![
                Cell::from(g.card_name.clone()),
                Cell::from(format!("{model} ({kind})")),
                cell(temp_c(&t, "edge"), "C", 80.0),
                cell(temp_c(&t, "junction"), "C", 95.0),
                cell(temp_c(&t, "mem"), "C", 90.0),
                cell(t.power_w, "W", 250.0),
                Cell::from(t.gfx_clock_mhz.map(|x| format!("{x}MHz")).unwrap_or("-".into())),
                Cell::from(cap_str),
            ])
        })
        .collect();
    let header = Row::new(vec!["CARD", "MODEL", "EDGE", "JUNC", "MEM", "POWER", "SCLK", "PWR_CAP"]);
    let table = Table::new(
        rows,
        [
            Constraint::Length(6),
            Constraint::Min(30),
            Constraint::Length(7),
            Constraint::Length(7),
            Constraint::Length(7),
            Constraint::Length(8),
            Constraint::Length(9),
            Constraint::Length(12),
        ],
    )
    .header(header.style(Style::default().add_modifier(Modifier::BOLD)))
    .block(
        Block::default()
            .borders(Borders::ALL)
            .title(" InferTune — live "),
    );
    f.render_widget(table, area);

    let hint = Paragraph::new(Line::from(vec![Span::styled(
        " q: quit   refresh: 1s   read-only",
        Style::default().fg(Color::DarkGray),
    )]));
    f.render_widget(
        hint,
        Rect {
            x: 0,
            y: area.height.saturating_sub(1),
            width: area.width,
            height: 1,
        },
    );
}
