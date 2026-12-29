// Windows Named Pipe client implementation for infertune_web.
// ABI-exact with Blood v0.0.23 extern service (slices pass ptr, size_t).
#include "win_pipe_client.h"

#ifdef _WIN32

#include <string.h>
#include <windows.h>

int32_t win_pipe_client_validate_path(const uint8_t *path, size_t path_len) {
    if (!path || path_len < 9) return 0;
    return (memcmp(path, LOCAL_PIPE_PREFIX, 9) == 0) ? 1 : 0;
}

void *win_pipe_client_open(const uint8_t *path, size_t path_len, int32_t timeout_ms) {
    if (!path || path_len == 0 || path_len >= 260) return NULL;
    char zpath[260];
    memcpy(zpath, path, path_len);
    zpath[path_len] = '\0';

    DWORD deadline = GetTickCount() + (DWORD)(timeout_ms > 0 ? timeout_ms : 0);

    for (;;) {
        HANDLE h = CreateFileA(
            zpath,
            PIPE_CLIENT_ACCESS,
            0,
            NULL,
            OPEN_EXISTING,
            0,
            NULL
        );

        if (h != INVALID_HANDLE_VALUE) {
            return (void *)h;
        }

        DWORD err = GetLastError();
        if (err != ERROR_PIPE_BUSY && err != ERROR_FILE_NOT_FOUND && err != ERROR_SEM_TIMEOUT) {
            return NULL;
        }

        if (GetTickCount() >= deadline) {
            return NULL;
        }

        WaitNamedPipeA(zpath, 250);
    }
}

int32_t win_pipe_client_read(void *pipe, uint8_t *buf, size_t buf_len, int32_t max_bytes) {
    if (!pipe || pipe == (void *)INVALID_HANDLE_VALUE || !buf || max_bytes <= 0) return -1;
    size_t want = (size_t)max_bytes;
    if (want > buf_len) want = buf_len;
    DWORD bytes_read = 0;
    BOOL ok = ReadFile((HANDLE)pipe, buf, (DWORD)want, &bytes_read, NULL);
    if (!ok) return -1;
    return (int32_t)bytes_read;
}

int32_t win_pipe_client_write(void *pipe, const uint8_t *data, size_t data_len, int32_t len) {
    if (!pipe || pipe == (void *)INVALID_HANDLE_VALUE || !data || len < 0) return 0;
    size_t want = (size_t)len;
    if (want > data_len) want = data_len;
    DWORD bytes_written = 0;
    BOOL ok = WriteFile((HANDLE)pipe, data, (DWORD)want, &bytes_written, NULL);
    return (ok && (size_t)bytes_written == want) ? 1 : 0;
}

void win_pipe_client_close(void *pipe) {
    if (pipe && pipe != (void *)INVALID_HANDLE_VALUE) {
        CloseHandle((HANDLE)pipe);
    }
}

#else // !_WIN32

int32_t win_pipe_client_validate_path(const uint8_t *path, size_t path_len) { (void)path; (void)path_len; return 0; }
void *win_pipe_client_open(const uint8_t *path, size_t path_len, int32_t timeout_ms) { (void)path; (void)path_len; (void)timeout_ms; return NULL; }
int32_t win_pipe_client_read(void *pipe, uint8_t *buf, size_t buf_len, int32_t max_bytes) { (void)pipe; (void)buf; (void)buf_len; (void)max_bytes; return -1; }
int32_t win_pipe_client_write(void *pipe, const uint8_t *data, size_t data_len, int32_t len) { (void)pipe; (void)data; (void)data_len; (void)len; return 0; }
void win_pipe_client_close(void *pipe) { (void)pipe; }

#endif // _WIN32
