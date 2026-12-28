// Windows Named Pipe server + SCM bridge for infertuned.
// Clean #else stub for Linux (no-op, zero overhead).
#ifndef WIN_PIPE_SCM_H
#define WIN_PIPE_SCM_H

#ifdef _WIN32

#include <windows.h>

// Pipe constants matching daemon/windows_pipe.py
#ifndef LOCAL_PIPE_PREFIX
#define LOCAL_PIPE_PREFIX "\\\\.\\pipe\\"
#endif
#ifndef PIPE_USER_GROUP
#define PIPE_USER_GROUP "RadeonTune Users"
#endif
#ifndef PIPE_CLIENT_ACCESS
#define PIPE_CLIENT_ACCESS (0x0001 | 0x0002 | 0x0080 | 0x0100 | 0x00020000 | 0x00100000)
#endif
#ifndef PIPE_FULL_ACCESS
#define PIPE_FULL_ACCESS 0x001F01FF
#endif
#ifndef ERROR_PIPE_CONNECTED
#define ERROR_PIPE_CONNECTED 535
#endif
#ifndef ERROR_BROKEN_PIPE
#define ERROR_BROKEN_PIPE 109
#endif
#ifndef ERROR_NO_DATA
#define ERROR_NO_DATA 232
#endif
#ifndef ERROR_OPERATION_ABORTED
#define ERROR_OPERATION_ABORTED 995
#endif

// SCM status codes matching daemon/windows_service.py
#ifndef SERVICE_START_PENDING
#define SERVICE_START_PENDING 2
#endif
#ifndef SERVICE_RUNNING
#define SERVICE_RUNNING 4
#endif
#ifndef SERVICE_STOP_PENDING
#define SERVICE_STOP_PENDING 3
#endif
#ifndef SERVICE_STOPPED
#define SERVICE_STOPPED 1
#endif

typedef struct WinPipeServer {
    HANDLE listener;
    char pipe_path[256];
    int mock_mode;
    int running;
} WinPipeServer;

typedef struct ScmReporter {
    SERVICE_STATUS status;
    int reported;
    int failure_code;
} ScmReporter;

// Validate a Windows named-pipe path starts with \\.\pipe\
int win_pipe_validate_path(const char *path);

// Build a SECURITY_ATTRIBUTES with DACL (LocalSystem + Administrators full,
// RadeonTune Users or current user in --mock read/write).
// Returns 1 on success, 0 on failure. Caller must free the returned attrs.
int win_pipe_build_dacl(int mock_mode, void **out_attrs);

// Create a named-pipe listener with the given DACL.
// Returns INVALID_HANDLE_VALUE on failure.
HANDLE win_pipe_create_listener(const char *path, void *sa, int first_instance);

// Accept one client connection (blocking). Returns the client handle.
HANDLE win_pipe_accept(HANDLE listener);

// Read up to max_bytes from the pipe. Returns bytes read, or -1 on error/EOF.
int win_pipe_read(HANDLE pipe, char *buf, int max_bytes);

// Write all bytes to the pipe. Returns 1 on success, 0 on failure.
int win_pipe_write(HANDLE pipe, const char *data, int len);

// Close the pipe and cancel any blocked I/O threads.
void win_pipe_close(HANDLE pipe);

// Cancel synchronous I/O on a thread (wakes ReadFile/ConnectNamedPipe).
void win_pipe_cancel_sync_io(DWORD thread_id);

// SCM lifecycle helpers.
void scm_report_state(ScmReporter *rep, int state, int force);
void scm_report_failure(ScmReporter *rep, const char *reason, int code);

#else // !_WIN32

// Linux stubs: all functions are no-ops returning safe defaults.
typedef struct WinPipeServer { int _unused; } WinPipeServer;
typedef struct ScmReporter { int reported; int failure_code; } ScmReporter;

int win_pipe_validate_path(const char *path) { (void)path; return 0; }
int win_pipe_build_dacl(int mock, void **out) { (void)mock; (void)out; return 0; }
void *win_pipe_create_listener(const char *path, void *sa, int first) { (void)path; (void)sa; (void)first; return (void *)0; }
void *win_pipe_accept(void *listener) { (void)listener; return (void *)0; }
int win_pipe_read(void *pipe, char *buf, int max) { (void)pipe; (void)buf; (void)max; return -1; }
int win_pipe_write(void *pipe, const char *data, int len) { (void)pipe; (void)data; (void)len; return 0; }
void win_pipe_close(void *pipe) { (void)pipe; }
void win_pipe_cancel_sync_io(unsigned long tid) { (void)tid; }
void scm_report_state(void *rep, int state, int force) { (void)rep; (void)state; (void)force; }
void scm_report_failure(void *rep, const char *reason, int code) { (void)rep; (void)reason; (void)code; }

#endif // _WIN32

#endif // WIN_PIPE_SCM_H