#define WIN32_LEAN_AND_MEAN
#include <windows.h>

#define ARRAY_SIZE(array) (sizeof(array) / sizeof((array)[0]))

static WCHAR module_path[32768];
static WCHAR interpreter[32768];
static char details_utf8[3584];
static WCHAR details[4096];
static const WCHAR title[] = L"桌面游乐场";

static int failure(const WCHAR *message)
{
    MessageBoxW(NULL, message, title, MB_OK | MB_ICONERROR | MB_SETFOREGROUND);
    return 1;
}

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE previous, PWSTR arguments, int show)
{
    (void)instance;
    (void)previous;
    (void)arguments;
    (void)show;

    DWORD length = GetModuleFileNameW(NULL, module_path, ARRAY_SIZE(module_path));
    if (!length || length >= ARRAY_SIZE(module_path)) {
        return failure(L"无法确定游乐场所在的文件夹。");
    }
    while (length > 0 && module_path[length - 1] != L'\\') {
        length--;
    }
    module_path[length] = L'\0';
    if (!length || !SetCurrentDirectoryW(module_path)) {
        return failure(L"无法进入游乐场文件夹。");
    }

    const WCHAR python[] = L"runtime\\python.exe";
    const WCHAR script[] = L"scripts\\launch.py";
    if (GetFileAttributesW(python) == INVALID_FILE_ATTRIBUTES ||
        GetFileAttributesW(script) == INVALID_FILE_ATTRIBUTES) {
        return failure(L"请先完整解压 ZIP，再双击桌面游乐场.exe。请把它和配套文件夹放在一起。");
    }
    length = GetFullPathNameW(python, ARRAY_SIZE(interpreter), interpreter, NULL);
    if (!length || length >= ARRAY_SIZE(interpreter)) {
        return failure(L"无法找到内置的 Python 运行时。");
    }

    SECURITY_ATTRIBUTES inheritance = {sizeof(inheritance), NULL, TRUE};
    HANDLE reader, writer;
    if (!CreatePipe(&reader, &writer, &inheritance, 0)) {
        return failure(L"无法启动游乐场的输出通道。");
    }
    if (!SetHandleInformation(reader, HANDLE_FLAG_INHERIT, 0)) {
        CloseHandle(reader);
        CloseHandle(writer);
        return failure(L"无法启动游乐场的输出通道。");
    }

    HANDLE null_input = CreateFileW(L"NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                                   &inheritance, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (null_input == INVALID_HANDLE_VALUE) {
        CloseHandle(reader);
        CloseHandle(writer);
        return failure(L"无法打开游乐场的输入通道。");
    }

    STARTUPINFOW startup = {0};
    PROCESS_INFORMATION process = {0};
    startup.cb = sizeof(startup);
    startup.dwFlags = STARTF_USESTDHANDLES;
    startup.hStdInput = null_input;
    startup.hStdOutput = writer;
    startup.hStdError = writer;
    WCHAR command[] = L"\"runtime\\python.exe\" -X utf8 -B \"scripts\\launch.py\" --detach --create-shortcut";
    BOOL started = CreateProcessW(interpreter, command, NULL, NULL, TRUE, CREATE_NO_WINDOW,
                                  NULL, module_path, &startup, &process);
    DWORD error = started ? ERROR_SUCCESS : GetLastError();
    CloseHandle(null_input);
    CloseHandle(writer);
    if (!started) {
        CloseHandle(reader);
        if (error == ERROR_BAD_EXE_FORMAT || error == ERROR_EXE_MACHINE_TYPE_MISMATCH) {
            return failure(L"这份安装包和电脑架构不匹配。Intel 或 AMD 请选择 x64，ARM 电脑请选择 ARM64。");
        }
        return failure(L"无法启动内置运行时。请重新解压与电脑架构匹配的便携包。");
    }

    CloseHandle(process.hThread);
    // Read to EOF before waiting, so full diagnostic pipes cannot stall the child.
    char chunk[512];
    DWORD received;
    DWORD used = 0;
    while (ReadFile(reader, chunk, sizeof(chunk), &received, NULL) && received) {
        for (DWORD i = 0; i < received && used < ARRAY_SIZE(details_utf8); i++) {
            details_utf8[used++] = chunk[i];
        }
    }
    CloseHandle(reader);
    DWORD exit_code = 1;
    if (WaitForSingleObject(process.hProcess, INFINITE) == WAIT_OBJECT_0) {
        GetExitCodeProcess(process.hProcess, &exit_code);
    }
    CloseHandle(process.hProcess);

    if (exit_code == 0) {
        return 0;
    }
    int written = MultiByteToWideChar(CP_UTF8, 0, details_utf8, (int)used,
                                      details, ARRAY_SIZE(details) - 1);
    if (written > 0) {
        details[written] = L'\0';
        return failure(details);
    }
    return failure(L"游乐场没有启动成功。请确认已安装 Edge 或 Chrome，然后再试一次。");
}
