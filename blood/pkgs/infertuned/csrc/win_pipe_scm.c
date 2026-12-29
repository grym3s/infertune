// Windows Named Pipe server + SCM bridge implementation.
// ABI-exact with Blood v0.0.23 extern service (slices pass ptr, size_t).
#include "win_pipe_scm.h"

#ifdef _WIN32

#include <stdlib.h>
#include <string.h>
#include <windows.h>
#include <sddl.h>

static SERVICE_STATUS_HANDLE g_scm_handle = NULL;
static SERVICE_STATUS g_scm_status = {0};

static int copy_path_z(const uint8_t *path, size_t path_len, char *out, size_t cap) {
    if (!path || path_len == 0 || path_len >= cap) return 0;
    memcpy(out, path, path_len);
    out[path_len] = '\0';
    return 1;
}

int32_t win_pipe_validate_path(const uint8_t *path, size_t path_len) {
    if (!path || path_len < 9) return 0;
    return (memcmp(path, LOCAL_PIPE_PREFIX, 9) == 0) ? 1 : 0;
}

int32_t win_pipe_build_dacl(int32_t mock_mode, void **out_attrs) {
    if (!out_attrs) return 0;
    *out_attrs = NULL;

    const char *sddl = mock_mode
        ? "D:P(A;;GA;;;BA)(A;;GA;;;SY)(A;;GRGWGX;;;IU)"
        : "D:P(A;;GA;;;BA)(A;;GA;;;SY)(A;;GRGWGX;;;AU)";

    PSECURITY_DESCRIPTOR sd = NULL;
    if (!ConvertStringSecurityDescriptorToSecurityDescriptorA(
            sddl, SDDL_REVISION_1, &sd, NULL)) {
        return 0;
    }

    SECURITY_ATTRIBUTES *sa = (SECURITY_ATTRIBUTES *)malloc(sizeof(SECURITY_ATTRIBUTES));
    if (!sa) {
        LocalFree(sd);
        return 0;
    }

    sa->nLength = sizeof(SECURITY_ATTRIBUTES);
    sa->bInheritHandle = FALSE;
    sa->lpSecurityDescriptor = sd;

    *out_attrs = sa;
    return 1;
}

void win_pipe_free_dacl(void *sa_ptr) {
    if (!sa_ptr) return;
    SECURITY_ATTRIBUTES *sa = (SECURITY_ATTRIBUTES *)sa_ptr;
    if (sa->lpSecurityDescriptor) {
        LocalFree(sa->lpSecurityDescriptor);
    }
    free(sa);
}

void *win_pipe_create_listener(const uint8_t *path, size_t path_len, void *sa, int32_t first_instance) {
    char zpath[260];
    if (!copy_path_z(path, path_len, zpath, sizeof(zpath))) return NULL;

    DWORD access = PIPE_ACCESS_DUPLEX;
    if (first_instance) {
        access |= FILE_FLAG_FIRST_PIPE_INSTANCE;
    }
    DWORD mode = PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS;

    HANDLE h = CreateNamedPipeA(
        zpath,
        access,
        mode,
        32,
        65536,
        65536,
        0,
        (LPSECURITY_ATTRIBUTES)sa
    );
    return (h == INVALID_HANDLE_VALUE) ? NULL : (void *)h;
}

void *win_pipe_accept(void *listener) {
    if (!listener) return NULL;
    HANDLE h = (HANDLE)listener;
    BOOL connected = ConnectNamedPipe(h, NULL);
    if (connected || GetLastError() == ERROR_PIPE_CONNECTED) {
        return listener;
    }
    return NULL;
}

int32_t win_pipe_read(void *pipe, uint8_t *buf, size_t buf_len, int32_t max_bytes) {
    if (!pipe || !buf || max_bytes <= 0) return -1;
    size_t want = (size_t)max_bytes;
    if (want > buf_len) want = buf_len;
    DWORD bytes_read = 0;
    BOOL ok = ReadFile((HANDLE)pipe, buf, (DWORD)want, &bytes_read, NULL);
    if (!ok) return -1;
    return (int32_t)bytes_read;
}

int32_t win_pipe_write(void *pipe, const uint8_t *data, size_t data_len, int32_t len) {
    if (!pipe || !data || len < 0) return 0;
    size_t want = (size_t)len;
    if (want > data_len) want = data_len;
    DWORD bytes_written = 0;
    BOOL ok = WriteFile((HANDLE)pipe, data, (DWORD)want, &bytes_written, NULL);
    return (ok && (size_t)bytes_written == want) ? 1 : 0;
}

void win_pipe_close(void *pipe) {
    if (pipe && pipe != (void *)INVALID_HANDLE_VALUE) {
        CloseHandle((HANDLE)pipe);
    }
}

void win_pipe_cancel_sync_io(uint32_t thread_id) {
    HANDLE hThread = OpenThread(THREAD_TERMINATE, FALSE, (DWORD)thread_id);
    if (hThread) {
        CancelSynchronousIo(hThread);
        CloseHandle(hThread);
    }
}

void scm_report_state(ScmReporter *rep, int32_t state, int32_t force) {
    if (!rep) return;
    if (rep->reported && (DWORD)state == g_scm_status.dwCurrentState && !force) {
        return;
    }
    g_scm_status.dwCurrentState = (DWORD)state;
    rep->reported = 1;
    if (g_scm_handle != NULL) {
        SetServiceStatus(g_scm_handle, &g_scm_status);
    }
}

void scm_report_failure(ScmReporter *rep, const uint8_t *reason, size_t reason_len, int32_t code) {
    if (!rep) return;
    rep->failure_code = code;
    (void)reason;
    (void)reason_len;
}

#else // !_WIN32

int32_t win_pipe_validate_path(const uint8_t *path, size_t path_len) { (void)path; (void)path_len; return 0; }
int32_t win_pipe_build_dacl(int32_t mock_mode, void **out_attrs) { (void)mock_mode; if (out_attrs) *out_attrs = NULL; return 0; }
void win_pipe_free_dacl(void *sa) { (void)sa; }
void *win_pipe_create_listener(const uint8_t *path, size_t path_len, void *sa, int32_t first_instance) { (void)path; (void)path_len; (void)sa; (void)first_instance; return NULL; }
void *win_pipe_accept(void *listener) { (void)listener; return NULL; }
int32_t win_pipe_read(void *pipe, uint8_t *buf, size_t buf_len, int32_t max_bytes) { (void)pipe; (void)buf; (void)buf_len; (void)max_bytes; return -1; }
int32_t win_pipe_write(void *pipe, const uint8_t *data, size_t data_len, int32_t len) { (void)pipe; (void)data; (void)data_len; (void)len; return 0; }
void win_pipe_close(void *pipe) { (void)pipe; }
void win_pipe_cancel_sync_io(uint32_t thread_id) { (void)thread_id; }
void scm_report_state(ScmReporter *rep, int32_t state, int32_t force) { (void)rep; (void)state; (void)force; }
void scm_report_failure(ScmReporter *rep, const uint8_t *reason, size_t reason_len, int32_t code) { (void)rep; (void)reason; (void)reason_len; (void)code; }

#endif // _WIN32
