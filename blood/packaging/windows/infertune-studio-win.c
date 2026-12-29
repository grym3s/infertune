/*
 * InferTune Studio — Native Windows GUI Launcher (infertune-studio.exe)
 * Pure Unicode Win32 SUBSYSTEM:WINDOWS wrapper (zero console window flash):
 *   1. Locates sibling infertune-web-blood.exe next to itself.
 *   2. Checks if 127.0.0.1:<port> is already listening; if not, spawns
 *      infertune-web-blood.exe hidden inside a Kill-on-Close Job Object
 *      (auto-passing --pipe \\.\pipe\tunerd when live daemon is running,
 *      or --mock on port 7798 when launched with --mock).
 *   3. Polls 127.0.0.1:<port> until ready (up to 5s).
 *   4. Launches borderless Microsoft Edge --app window (fallback Chrome,
 *      then ShellExecuteW default browser) with isolated profile dir,
 *      waits for the window process to exit, and cleanly terminates any
 *      backend it spawned.
 */

#ifdef _WIN32
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <shellapi.h>
#include <wchar.h>

#ifndef IDI_APPICON
#define IDI_APPICON 1
#endif

static int port_is_listening(unsigned short port) {
    SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (s == INVALID_SOCKET) return 0;
    struct sockaddr_in addr;
    ZeroMemory(&addr, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    int ok = (connect(s, (struct sockaddr *)&addr, sizeof(addr)) == 0);
    closesocket(s);
    return ok;
}

static int file_exists_w(const wchar_t *path) {
    DWORD attr = GetFileAttributesW(path);
    return (attr != INVALID_FILE_ATTRIBUTES) && !(attr & FILE_ATTRIBUTE_DIRECTORY);
}

static int find_browser_exe(wchar_t *out, size_t cap) {
    const wchar_t *candidates[] = {
        L"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
        L"C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
        L"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
        L"C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
    };
    for (size_t i = 0; i < sizeof(candidates) / sizeof(candidates[0]); ++i) {
        if (file_exists_w(candidates[i])) {
            wcsncpy_s(out, cap, candidates[i], _TRUNCATE);
            return 1;
        }
    }
    if (SearchPathW(NULL, L"msedge.exe", NULL, (DWORD)cap, out, NULL) > 0) return 1;
    if (SearchPathW(NULL, L"chrome.exe", NULL, (DWORD)cap, out, NULL) > 0) return 1;
    return 0;
}

int WINAPI wWinMain(HINSTANCE hInstance, HINSTANCE hPrevInstance, LPWSTR lpCmdLine, int nCmdShow) {
    (void)hInstance;
    (void)hPrevInstance;
    (void)nCmdShow;

    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) return 1;

    int is_mock = (lpCmdLine && wcsstr(lpCmdLine, L"--mock") != NULL);
    unsigned short port = is_mock ? 7798 : 7797;

    wchar_t exe_dir[MAX_PATH];
    DWORD n = GetModuleFileNameW(NULL, exe_dir, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) { WSACleanup(); return 1; }
    wchar_t *slash = wcsrchr(exe_dir, L'\\');
    if (slash) *slash = L'\0';

    wchar_t web_exe[MAX_PATH];
    _snwprintf_s(web_exe, MAX_PATH, _TRUNCATE, L"%s\\infertune-web-blood.exe", exe_dir);

    HANDLE hJob = NULL;
    PROCESS_INFORMATION web_pi;
    ZeroMemory(&web_pi, sizeof(web_pi));
    int spawned_backend = 0;

    if (!port_is_listening(port)) {
        if (!file_exists_w(web_exe)) {
            MessageBoxW(NULL,
                L"Missing infertune-web-blood.exe next to infertune-studio.exe.\nReinstall InferTune Studio.",
                L"InferTune Studio", MB_OK | MB_ICONERROR);
            WSACleanup();
            return 2;
        }

        int pipe_ready = (!is_mock) && WaitNamedPipeW(L"\\\\.\\pipe\\tunerd", 50);
        wchar_t web_cmd[1024];
        if (is_mock) {
            _snwprintf_s(web_cmd, 1024, _TRUNCATE,
                L"\"%s\" --mock --port %u --interval-ms 500", web_exe, (unsigned)port);
        } else if (pipe_ready) {
            _snwprintf_s(web_cmd, 1024, _TRUNCATE,
                L"\"%s\" --pipe \\\\.\\pipe\\tunerd --port %u --interval-ms 500", web_exe, (unsigned)port);
        } else {
            _snwprintf_s(web_cmd, 1024, _TRUNCATE,
                L"\"%s\" --port %u --interval-ms 500", web_exe, (unsigned)port);
        }

        hJob = CreateJobObjectW(NULL, NULL);
        if (hJob) {
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION jeli;
            ZeroMemory(&jeli, sizeof(jeli));
            jeli.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            SetInformationJobObject(hJob, JobObjectExtendedLimitInformation, &jeli, sizeof(jeli));
        }

        STARTUPINFOW si;
        ZeroMemory(&si, sizeof(si));
        si.cb = sizeof(si);
        si.dwFlags = STARTF_USESHOWWINDOW;
        si.wShowWindow = SW_HIDE;

        if (!CreateProcessW(web_exe, web_cmd, NULL, NULL, FALSE,
                            CREATE_NO_WINDOW, NULL, exe_dir, &si, &web_pi)) {
            MessageBoxW(NULL, L"Failed to start infertune-web-blood.exe.",
                        L"InferTune Studio", MB_OK | MB_ICONERROR);
            if (hJob) CloseHandle(hJob);
            WSACleanup();
            return 3;
        }
        if (hJob) AssignProcessToJobObject(hJob, web_pi.hProcess);
        spawned_backend = 1;

        int ready = 0;
        for (int i = 0; i < 50; ++i) {
            if (port_is_listening(port)) { ready = 1; break; }
            Sleep(100);
        }
        if (!ready) {
            MessageBoxW(NULL, L"InferTune Studio backend did not become ready on localhost.",
                        L"InferTune Studio", MB_OK | MB_ICONERROR);
            TerminateProcess(web_pi.hProcess, 1);
            CloseHandle(web_pi.hThread);
            CloseHandle(web_pi.hProcess);
            if (hJob) CloseHandle(hJob);
            WSACleanup();
            return 4;
        }
    }

    wchar_t local_app[MAX_PATH];
    if (GetEnvironmentVariableW(L"LOCALAPPDATA", local_app, MAX_PATH) == 0) {
        wcsncpy_s(local_app, MAX_PATH, exe_dir, _TRUNCATE);
    }
    wchar_t profile_dir[MAX_PATH];
    _snwprintf_s(profile_dir, MAX_PATH, _TRUNCATE,
        L"%s\\InferTuneStudio\\profile-%s", local_app, is_mock ? L"mock" : L"live");

    wchar_t browser_exe[MAX_PATH];
    if (find_browser_exe(browser_exe, MAX_PATH)) {
        wchar_t app_cmd[1536];
        _snwprintf_s(app_cmd, 1536, _TRUNCATE,
            L"\"%s\" --app=http://127.0.0.1:%u --window-size=1440,900 "
            L"--user-data-dir=\"%s\" --no-first-run --no-default-browser-check",
            browser_exe, (unsigned)port, profile_dir);

        STARTUPINFOW bsi;
        PROCESS_INFORMATION bpi;
        ZeroMemory(&bsi, sizeof(bsi));
        ZeroMemory(&bpi, sizeof(bpi));
        bsi.cb = sizeof(bsi);
        if (CreateProcessW(browser_exe, app_cmd, NULL, NULL, FALSE,
                           0, NULL, NULL, &bsi, &bpi)) {
            WaitForSingleObject(bpi.hProcess, INFINITE);
            CloseHandle(bpi.hThread);
            CloseHandle(bpi.hProcess);
        }
    } else {
        wchar_t url[128];
        _snwprintf_s(url, 128, _TRUNCATE, L"http://127.0.0.1:%u", (unsigned)port);
        ShellExecuteW(NULL, L"open", url, NULL, NULL, SW_SHOWNORMAL);
        if (spawned_backend) WaitForSingleObject(web_pi.hProcess, INFINITE);
    }

    if (spawned_backend) {
        TerminateProcess(web_pi.hProcess, 0);
        CloseHandle(web_pi.hThread);
        CloseHandle(web_pi.hProcess);
    }
    if (hJob) CloseHandle(hJob);
    WSACleanup();
    return 0;
}

#else /* Non-Windows syntax validation fallback */

int main(void) {
    return 0;
}

#endif /* _WIN32 */
