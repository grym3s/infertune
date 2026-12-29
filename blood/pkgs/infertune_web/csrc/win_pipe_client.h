// Windows Named Pipe client header for infertune_web (ABI-exact with Blood v0.0.23 slice ptr+len).
#ifndef WIN_PIPE_CLIENT_H
#define WIN_PIPE_CLIENT_H

#include <stddef.h>
#include <stdint.h>

#ifdef _WIN32
#include <windows.h>
#ifndef LOCAL_PIPE_PREFIX
#define LOCAL_PIPE_PREFIX "\\\\.\\pipe\\"
#endif
#ifndef PIPE_CLIENT_ACCESS
#define PIPE_CLIENT_ACCESS (0x0001 | 0x0002 | 0x0080 | 0x0100 | 0x00020000 | 0x00100000)
#endif
#endif

int32_t win_pipe_client_validate_path(const uint8_t *path, size_t path_len);
void *win_pipe_client_open(const uint8_t *path, size_t path_len, int32_t timeout_ms);
int32_t win_pipe_client_read(void *pipe, uint8_t *buf, size_t buf_len, int32_t max_bytes);
int32_t win_pipe_client_write(void *pipe, const uint8_t *data, size_t data_len, int32_t len);
void win_pipe_client_close(void *pipe);

#endif // WIN_PIPE_CLIENT_H
