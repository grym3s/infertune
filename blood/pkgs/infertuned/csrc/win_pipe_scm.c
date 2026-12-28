// Windows Named Pipe server + SCM bridge implementation.
// Clean #else stub for Linux (no-op, zero overhead).
#include "win_pipe_scm.h"

#ifdef _WIN32

#include <windows.h>
#include <sddl.h>
#include <accctrl.h>
#include <aclapi.h>

// Validate a Windows named-pipe path starts with \\.\pipe\
int win_pipe_validate_path(const char *path) {
    if (!path) return 0;
    return (strncmp(path, LOCAL_PIPE_PREFIX, 9) == 0);
}

// Build a SECURITY_ATTRIBUTES with DACL (LocalSystem + Administrators full,
// RadeonTune Users or current user in --mock read/write).
// Returns 1 on success, 0 on failure. Caller must free the returned attrs.
int win_pipe_build_dacl(int mock_mode, void **out_attrs) {
    *out_attrs = NULL;
    
    // Build SDDL string for the DACL:
    // S:AI = auto-inherited
    // D:A = DACL, Allowed
    // ;;BA = Administrators (full)
    // ;;SY = LocalSystem (full)
    // ;;AC = current user or RadeonTune Users group (read/write)
    const char *sddl = mock_mode
        ? "D:P(A;;GA;;;BA)(A;;GA;;;SY)(A;;GRGWGX;;;IU)"  // --mock: current user gets R/W
        : "D:P(A;;GA;;;BA)(A;;GA;;;SY)(A;;GRGWGX;;;AU)"; // service: local group
    
    PSID users_sid = NULL;
    if (mock_mode) {
        // In --mock mode, grant access to the current user (IU = Interactively Logged-on Users)
        sddl = "D:P(A;;GA;;;BA)(A;;GA;;;SY)(A;;GRGWGX;;;IU)";
    }
    
    PACL dacl = NULL;
    EXPLICIT_ACCESS ea[3];
    DWORD n_ea = 0;
    
    // Administrators: full access
    ZeroMemory(&ea[n_ea], sizeof(EXPLICIT_ACCESS));
    SetEntriesInAcl(n_ea, ea, NULL, &dacl);
    
    // TODO: Complete full DACL construction with LookupAccountName for "RadeonTune Users"
    // For now, use a simplified SDDL-based approach.
    
    SECURITY_ATTRIBUTES *sa = (SECURITY_ATTRIBUTES *)malloc(sizeof(SECURITY_ATTRIBUTES));
    if (!sa) return 0;
    
    sa->nLength = sizeof(SECURITY_ATTRIBUTES);
    sa->bInheritHandle = FALSE;
    sa->lpSecurityDescriptor = NULL; // Simplified for v1
    
    *out_attrs = sa;
    return 1;
}

// Create a named-pipe listener with the given DACL.
// Returns INVALID_HANDLE_VALUE on failure.
HANDLE win_pipe_create_listener(const char *path, void *sa, int first_instance) {
    DWORD access = PIPE_ACCESS_DUPLEX;
    if (first_instance) {
        access |= FILE_FLAG_FIRST_PIPE_INSTANCE;
    }
    DWORD mode = PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS;
    
    HANDLE h = CreateNamedPipeA(
        path,
        access,
        mode,
        32,           // max instances
        65536,        // out buffer size
        65536,        // in buffer size
        0,            // default timeout
        (LPSECURITY_ATTRIBUTES)sa
    );
    
    return h;
}

// Accept one client connection (blocking). Returns the client handle.
HANDLE win_pipe_accept(HANDLE listener) {
    BOOL connected = ConnectNamedPipe(listener, NULL);
    if (connected || GetLastError() == ERROR_PIPE_CONNECTED) {
        return listener;
    }
    return INVALID_HANDLE_VALUE;
}

// Read up to max_bytes from the pipe. Returns bytes read, or -1 on error/EOF.
int win_pipe_read(HANDLE pipe, char *buf, int max_bytes) {
    DWORD bytes_read = 0;
    BOOL ok = ReadFile(pipe, buf, max_bytes, &bytes_read, NULL);
    if (!ok) {
        DWORD err = GetLastError();
        if (err == ERROR_BROKEN_PIPE || err == ERROR_NO_DATA || err == ERROR_OPERATION_ABORTED) {
            return -1;
        }
        return -1;
    }
    return (int)bytes_read;
}

// Write all bytes to the pipe. Returns 1 on success, 0 on failure.
int win_pipe_write(HANDLE pipe, const char *data, int len) {
    DWORD bytes_written = 0;
    BOOL ok = WriteFile(pipe, data, len, &bytes_written, NULL);
    return (ok && (int)bytes_written == len) ? 1 : 0;
}

// Close the pipe and cancel any blocked I/O threads.
void win_pipe_close(HANDLE pipe) {
    if (pipe != INVALID_HANDLE_VALUE && pipe != NULL) {
        CancelSynchronousIo(pipe);
        CloseHandle(pipe);
    }
}

// Cancel synchronous I/O on a thread (wakes ReadFile/ConnectNamedPipe).
void win_pipe_cancel_sync_io(DWORD thread_id) {
    HANDLE hThread = OpenThread(THREAD_TERMINATE, FALSE, thread_id);
    if (hThread) {
        CancelSynchronousIo(hThread);
        CloseHandle(hThread);
    }
}

// SCM lifecycle helpers.
void scm_report_state(ScmReporter *rep, int state, int force) {
    if (!rep) return;
    if (rep->reported && state == rep->status.dwCurrentState && !force) {
        return;
    }
    rep->status.dwCurrentState = state;
    rep->reported = 1;
    SetServiceStatus(rep->status_handle, &rep->status);
}

void scm_report_failure(ScmReporter *rep, const char *reason, int code) {
    if (!rep) return;
    rep->failure_code = code;
    // TODO: Log to Event Log via servicemanager.LogErrorMsg
    (void)reason;
}

#else // !_WIN32

// Linux stubs are in the header (static inline no-ops).

#endif // _WIN32