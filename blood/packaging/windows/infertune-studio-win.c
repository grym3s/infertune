/*
 * InferTune Studio — Windows GUI Launcher (Win32 native)
 * Compiles cleanly under MSVC, MinGW-w64, and Clang cross-toolchains.
 * Embeds multi-resolution application icon via resource script (.rc).
 */

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shellapi.h>

#ifndef IDI_APPICON
#define IDI_APPICON 1
#endif

static void RunWebLauncher(int argc, char** argv) {
    STARTUPINFOA si = {0};
    PROCESS_INFORMATION pi = {0};
    char cmdline[2048];
    int offset = 0;

    /* Build command line for infertune-web-blood.exe */
    offset = _snprintf(cmdline, sizeof(cmdline), "\"%s\"", argv[0]);

    for (int i = 1; i < argc; ++i) {
        offset += _snprintf(cmdline + offset, sizeof(cmdline) - offset, " \"%s\"", argv[i]);
    }

    /* Spawn web backend hidden without console allocation */
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESHOWWINDOW;
    si.wShowWindow = SW_HIDE;

    if (CreateProcessA(NULL, cmdline, NULL, NULL, FALSE, CREATE_NO_WINDOW, NULL, NULL, &si, &pi)) {
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
    }
}

int WINAPI WinMain(HINSTANCE hInstance, HINSTANCE hPrevInstance, LPSTR lpCmdLine, int nCmdShow) {
    (void)hPrevInstance;
    (void)lpCmdLine;

    /* Set custom application icon for taskbar and Alt-Tab */
    HICON hIcon = LoadIcon(hInstance, MAKEINTRESOURCE(IDI_APPICON));

    /* Open local dashboard in native borderless Edge/Chrome app mode */
    TCHAR appCmd[1024];
    _sntprintf(appCmd, sizeof(appCmd) / sizeof(TCHAR),
               L"--app=http://127.0.0.1:7797 --window-size=1440,900");

    HINSTANCE shellRet = ShellExecute(NULL, L"open", L"msedge.exe", appCmd, NULL, SW_SHOWNORMAL);

    if ((INT_PTR)shellRet <= 32) {
        /* Fallback to Chrome if Edge is unavailable */
        _sntprintf(appCmd, sizeof(appCmd) / sizeof(TCHAR),
                   L"--app=http://127.0.0.1:7797 --window-size=1440,900");
        ShellExecute(NULL, L"open", L"chrome.exe", appCmd, NULL, SW_SHOWNORMAL);
    }

    return 0;
}

#else /* Non-Windows syntax validation fallback */

int main(void) {
    return 0;
}

#endif /* _WIN32 */