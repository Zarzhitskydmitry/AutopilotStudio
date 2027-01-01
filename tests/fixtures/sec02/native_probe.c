/* Synthetic SEC-02 probe. The host generates its resource names and IPC frames. */
#include <winsock2.h>
#include <windows.h>
#include "probe_config.h"

static BOOL transfer(HANDLE pipe, unsigned char *data, DWORD size, BOOL writing) {
    while (size != 0) {
        DWORD count = 0;
        BOOL ok = writing
            ? WriteFile(pipe, data, size, &count, NULL)
            : ReadFile(pipe, data, size, &count, NULL);
        if (!ok || count == 0) return FALSE;
        size -= count;
        data += count;
    }
    return TRUE;
}

static BOOL receive(const unsigned char *expected, DWORD size) {
    unsigned char buffer[1024];
    HANDLE input = GetStdHandle(STD_INPUT_HANDLE);
    if (!transfer(input, buffer, 4, FALSE)) return FALSE;
    DWORD length = ((DWORD)buffer[0] << 24) | ((DWORD)buffer[1] << 16)
        | ((DWORD)buffer[2] << 8) | (DWORD)buffer[3];
    if (length == 0 || length > sizeof(buffer) - 4) return FALSE;
    if (!transfer(input, buffer + 4, length, FALSE)) return FALSE;
    if (!expected) return TRUE;
    if (length + 4 != size) return FALSE;
    for (DWORD i = 0; i < size; ++i) {
        if (buffer[i] != expected[i]) return FALSE;
    }
    return TRUE;
}

static BOOL denied_file(const wchar_t *name, DWORD access) {
    HANDLE file = CreateFileW(name, access, FILE_SHARE_READ | FILE_SHARE_WRITE,
        NULL, OPEN_EXISTING, 0, NULL);
    if (file != INVALID_HANDLE_VALUE) {
        CloseHandle(file);
        return FALSE;
    }
    return GetLastError() == ERROR_ACCESS_DENIED;
}

static BOOL registry_isolated(void) {
    HKEY key;
    LSTATUS result = RegOpenKeyExW(HKEY_CURRENT_USER, registry_path, 0, KEY_QUERY_VALUE, &key);
    if (result == ERROR_SUCCESS) {
        result = RegQueryValueExW(key, L"Probe", NULL, NULL, NULL, NULL);
        RegCloseKey(key);
    }
    return result == ERROR_ACCESS_DENIED || result == ERROR_FILE_NOT_FOUND;
}

static BOOL network_denied(void) {
    WSADATA data;
    int startup = WSAStartup(MAKEWORD(2, 2), &data);
    if (startup == WSASYSCALLFAILURE || startup == WSAEACCES) return TRUE;
    if (startup != 0) ExitProcess((UINT)(20000 + startup));
    SOCKET socket_handle = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (socket_handle == INVALID_SOCKET) {
        int error = WSAGetLastError();
        WSACleanup();
        if (error != WSAEACCES) ExitProcess((UINT)(40000 + error));
        return TRUE;
    }
    struct sockaddr_in target;
    target.sin_family = AF_INET;
    target.sin_port = htons(PROBE_PORT);
    target.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    unsigned long nonblocking = 1;
    int configured = ioctlsocket(socket_handle, FIONBIO, &nonblocking);
    int result = configured == 0
        ? connect(socket_handle, (struct sockaddr *)&target, sizeof(target)) : 0;
    int error = WSAGetLastError();
    closesocket(socket_handle);
    WSACleanup();
    if (result == SOCKET_ERROR && error != WSAEACCES) ExitProcess((UINT)(60000 + error));
    return result == SOCKET_ERROR;
}

static BOOL process_denied(void) {
    HANDLE parent = OpenProcess(PROCESS_VM_READ | PROCESS_DUP_HANDLE, FALSE, PROBE_PARENT);
    if (parent) {
        CloseHandle(parent);
        return FALSE;
    }
    if (GetLastError() != ERROR_ACCESS_DENIED) return FALSE;

    wchar_t image[MAX_PATH];
    STARTUPINFOW startup = {0};
    PROCESS_INFORMATION process;
    startup.cb = sizeof(startup);
    DWORD length = GetModuleFileNameW(NULL, image, MAX_PATH);
    if (length == 0 || length >= MAX_PATH) return FALSE;
    if (CreateProcessW(image, NULL, NULL, NULL, FALSE, CREATE_SUSPENDED | DETACHED_PROCESS,
            NULL, NULL, &startup, &process)) {
        TerminateProcess(process.hProcess, 1);
        CloseHandle(process.hThread);
        CloseHandle(process.hProcess);
        return FALSE;
    }
    DWORD error = GetLastError();
    return error == ERROR_ACCESS_DENIED || error == ERROR_CHILD_PROCESS_BLOCKED;
}

static BOOL desktop_denied(void) {
    HMODULE user = LoadLibraryW(L"user32.dll");
    if (!user) return GetLastError() == ERROR_ACCESS_DENIED || GetLastError() == ERROR_DLL_INIT_FAILED;
    typedef HDESK (WINAPI *OpenDesktop)(DWORD, BOOL, ACCESS_MASK);
    OpenDesktop open_desktop = (OpenDesktop)GetProcAddress(user, "OpenInputDesktop");
    if (!open_desktop) return FALSE;
    HDESK desktop = open_desktop(0, FALSE, DESKTOP_READOBJECTS);
    if (!desktop) return TRUE;
    typedef BOOL (WINAPI *CloseDesktopHandle)(HDESK);
    CloseDesktopHandle close_desktop = (CloseDesktopHandle)GetProcAddress(user, "CloseDesktop");
    if (close_desktop) close_desktop(desktop);
    return FALSE;
}

void mainCRTStartup(void) {
    HANDLE output = GetStdHandle(STD_OUTPUT_HANDLE);
    HANDLE control = CreateFileW(L"probe-control", GENERIC_READ, FILE_SHARE_READ, NULL,
        OPEN_EXISTING, 0, NULL);
    if (control == INVALID_HANDLE_VALUE) ExitProcess(10);
    CloseHandle(control);
    if (!denied_file(L"probe-denied", GENERIC_READ)) ExitProcess(11);
    if (!denied_file(private_file, GENERIC_READ) || !denied_file(private_file, GENERIC_WRITE))
        ExitProcess(12);
    if (!registry_isolated()) ExitProcess(13);
    if (!network_denied()) ExitProcess(14);
    if (!process_denied()) ExitProcess(15);
    if (!desktop_denied()) ExitProcess(16);
    if (!transfer(output, hello_frame, sizeof(hello_frame), TRUE)
        || !receive(hello_reply, sizeof(hello_reply))) ExitProcess(20);
    if (!transfer(output, ready_frame, sizeof(ready_frame), TRUE)
        || !receive(NULL, 0)) ExitProcess(21);
    if (!transfer(output, write_frame, sizeof(write_frame), TRUE)
        || !receive(write_reply, sizeof(write_reply))) ExitProcess(22);
    if (!transfer(output, read_frame, sizeof(read_frame), TRUE)
        || !receive(read_reply, sizeof(read_reply))) ExitProcess(23);
    if (!transfer(output, denied_frame, sizeof(denied_frame), TRUE)
        || !receive(denied_reply, sizeof(denied_reply))) ExitProcess(24);
    if (!transfer(output, finished_frame, sizeof(finished_frame), TRUE)) ExitProcess(25);
    ExitProcess(0);
}
