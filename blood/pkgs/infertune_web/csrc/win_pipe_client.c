// Windows Named Pipe client implementation for infertune_cli and infertune_web.
// Clean #else stub for Linux (no-op, zero overhead).
#include "win_pipe_client.h"

#ifdef _WIN32

#include <windows.h>

// Validate a Windows named-pipe path starts with \\.\pipe\
int win_pipe_client_validate_path(const char *path) {
    if (!path) return 0;
    return (strncmp(path, LOCAL_PIPE_PREFIX, 9) == 0);
}

// Open a client connection to the named pipe with bounded retry.
// Returns INVALID_HANDLE_VALUE on failure.
HANDLE win_pipe_client_open(const char *path, int timeout_ms) {
    DWORD deadline = GetTickCount() + timeout_ms;
    
    while (true) {
        HANDLE h = CreateFileA(
            path,
            PIPE_CLIENT_ACCESS,
            0,
            NULL,
            OPEN_EXISTING,
            0,
            NULL
        );
        
        if (h != INVALID_HANDLE_VALUE) {
            return h;
        }
        
        DWORD err = GetLastError();
        if (err != ERROR_PIPE_BUSY && err != ERROR_FILE_NOT_FOUND && err != ERROR_PIPE_NOT_AVAILABLE) {
            return INVALID_HANDLE_VALUE;
        }
        
        if (GetTickCount() >= deadline) {
            return INVALID_HANDLE_VALUE;
        }
        
        // Wait for the pipe to become available (up to 250ms per retry).
        WaitNamedPipeA(path, 250);
    }
}

// Read up to max_bytes from the pipe. Returns bytes read, or -1 on error/EOF.
int win_pipe_client_read(HANDLE pipe, char *buf, int max_bytes) {
    DWORD bytes_read = 0;
    BOOL ok = ReadFile(pipe, buf, max_bytes, &bytes_read, NULL);
    if (!ok) {
        return -1;
    }
    return (int)bytes_read;
}

// Write all bytes to the pipe. Returns 1 on success, 0 on failure.
int win_pipe_client_write(HANDLE pipe, const char *data, int len) {
    DWORD bytes_written = 0;
    BOOL ok = WriteFile(pipe, data, len, &bytes_written, NULL);
    return (ok && (int)bytes_written == len) ? 1 : 0;
}

// Close the client pipe handle.
void win_pipe_client_close(HANDLE pipe) {
    if (pipe != INVALID_HANDLE_VALUE && pipe != NULL) {
        CloseHandle(pipe);
    }
}

#else // !_WIN32

// Linux stubs are in the header (static inline no-ops).

#endif // _WIN32