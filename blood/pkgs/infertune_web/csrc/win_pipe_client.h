// Windows Named Pipe client for infertune_cli and infertune_web.
// Clean #else stub for Linux (no-op, zero overhead).
#ifndef WIN_PIPE_CLIENT_H
#define WIN_PIPE_CLIENT_H

#ifdef _WIN32

#include <windows.h>

#ifndef LOCAL_PIPE_PREFIX
#define LOCAL_PIPE_PREFIX "\\\\.\\pipe\\"
#endif
#ifndef PIPE_CLIENT_ACCESS
#define PIPE_CLIENT_ACCESS (0x0001 | 0x0002 | 0x0080 | 0x0100 | 0x00020000 | 0x00100000)
#endif
#ifndef ERROR_PIPE_BUSY
#define ERROR_PIPE_BUSY 231
#endif
#ifndef ERROR_FILE_NOT_FOUND
#define ERROR_FILE_NOT_FOUND 2
#endif
#ifndef ERROR_PIPE_NOT_AVAILABLE
#define ERROR_PIPE_NOT_AVAILABLE 121
#endif

// Validate a Windows named-pipe path starts with \\.\pipe\
int win_pipe_client_validate_path(const char *path);

// Open a client connection to the named pipe with bounded retry.
// Returns INVALID_HANDLE_VALUE on failure.
HANDLE win_pipe_client_open(const char *path, int timeout_ms);

// Read up to max_bytes from the pipe. Returns bytes read, or -1 on error/EOF.
int win_pipe_client_read(HANDLE pipe, char *buf, int max_bytes);

// Write all bytes to the pipe. Returns 1 on success, 0 on failure.
int win_pipe_client_write(HANDLE pipe, const char *data, int len);

// Close the client pipe handle.
void win_pipe_client_close(HANDLE pipe);

#else // !_WIN32

// Linux stubs: all functions are no-ops returning safe defaults.
static inline int win_pipe_client_validate_path(const char *path) { (void)path; return 0; }
static inline void *win_pipe_client_open(const char *path, int timeout_ms) { (void)path; (void)timeout_ms; return (void *)0; }
static inline int win_pipe_client_read(void *pipe, char *buf, int max) { (void)pipe; (void)buf; (void)max; return -1; }
static inline int win_pipe_client_write(void *pipe, const char *data, int len) { (void)pipe; (void)data; (void)len; return 0; }
static inline void win_pipe_client_close(void *pipe) { (void)pipe; }

#endif // _WIN32

#endif // WIN_PIPE_CLIENT_H