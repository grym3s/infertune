// Windows Named Pipe server + SCM bridge for infertuned.
// ABI-exact with Blood v0.0.23 extern service (slices pass ptr, size_t).
#ifndef WIN_PIPE_SCM_H
#define WIN_PIPE_SCM_H

#include <stddef.h>
#include <stdint.h>

// Matches @repr(C) struct ScmReporter in transport.blood exactly.
typedef struct ScmReporter {
    int32_t reported;
    int32_t failure_code;
} ScmReporter;

#ifdef _WIN32

#include <windows.h>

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

int32_t win_pipe_validate_path(const uint8_t *path, size_t path_len);
int32_t win_pipe_build_dacl(int32_t mock_mode, void **out_attrs);
void win_pipe_free_dacl(void *sa);
void *win_pipe_create_listener(const uint8_t *path, size_t path_len, void *sa, int32_t first_instance);
void *win_pipe_accept(void *listener);
int32_t win_pipe_read(void *pipe, uint8_t *buf, size_t buf_len, int32_t max_bytes);
int32_t win_pipe_write(void *pipe, const uint8_t *data, size_t data_len, int32_t len);
void win_pipe_close(void *pipe);
void win_pipe_cancel_sync_io(uint32_t thread_id);
void scm_report_state(ScmReporter *rep, int32_t state, int32_t force);
void scm_report_failure(ScmReporter *rep, const uint8_t *reason, size_t reason_len, int32_t code);

#else // !_WIN32

int32_t win_pipe_validate_path(const uint8_t *path, size_t path_len);
int32_t win_pipe_build_dacl(int32_t mock_mode, void **out_attrs);
void win_pipe_free_dacl(void *sa);
void *win_pipe_create_listener(const uint8_t *path, size_t path_len, void *sa, int32_t first_instance);
void *win_pipe_accept(void *listener);
int32_t win_pipe_read(void *pipe, uint8_t *buf, size_t buf_len, int32_t max_bytes);
int32_t win_pipe_write(void *pipe, const uint8_t *data, size_t data_len, int32_t len);
void win_pipe_close(void *pipe);
void win_pipe_cancel_sync_io(uint32_t thread_id);
void scm_report_state(ScmReporter *rep, int32_t state, int32_t force);
void scm_report_failure(ScmReporter *rep, const uint8_t *reason, size_t reason_len, int32_t code);

#endif // _WIN32

#endif // WIN_PIPE_SCM_H
