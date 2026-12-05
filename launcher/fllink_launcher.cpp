// FLLink.exe - starts FL Studio with FLLink loaded. Touches no FL settings.
// Usage: FLLink.exe [project.flp]      (any args are passed to FL Studio)
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shlwapi.h>
#include <string>
#include <vector>

static std::wstring dirOf(const std::wstring& p) { size_t k = p.find_last_of(L"\\/"); return k == std::wstring::npos ? L"." : p.substr(0, k); }

static std::wstring newestDll(const std::wstring& dir) {
    WIN32_FIND_DATAW fd; std::wstring best; FILETIME bt = {};
    for (auto sub : {L"\\core\\", L"\\"}) {
        HANDLE h = FindFirstFileW((dir + sub + L"fllink_core*.dll").c_str(), &fd);
        if (h == INVALID_HANDLE_VALUE) continue;
        do {
            if (CompareFileTime(&fd.ftLastWriteTime, &bt) > 0) { bt = fd.ftLastWriteTime; best = dir + sub + fd.cFileName; }
        } while (FindNextFileW(h, &fd));
        FindClose(h);
    }
    return best;
}

static std::wstring findFl() {
    // newest "FL Studio*" folder under Program Files that has FL64.exe
    wchar_t pf[MAX_PATH]; GetEnvironmentVariableW(L"ProgramW6432", pf, MAX_PATH);
    if (!pf[0]) GetEnvironmentVariableW(L"ProgramFiles", pf, MAX_PATH);
    std::wstring base = std::wstring(pf) + L"\\Image-Line\\";
    WIN32_FIND_DATAW fd; std::wstring best;
    HANDLE h = FindFirstFileW((base + L"FL Studio*").c_str(), &fd);
    if (h != INVALID_HANDLE_VALUE) {
        do {
            std::wstring exe = base + fd.cFileName + L"\\FL64.exe";
            if (GetFileAttributesW(exe.c_str()) != INVALID_FILE_ATTRIBUTES && exe > best) best = exe;
        } while (FindNextFileW(h, &fd));
        FindClose(h);
    }
    return best;
}

static bool inject(HANDLE proc, const std::wstring& dll) {
    size_t n = (dll.size() + 1) * sizeof(wchar_t);
    void* mem = VirtualAllocEx(proc, nullptr, n, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
    if (!mem || !WriteProcessMemory(proc, mem, dll.c_str(), n, nullptr)) return false;
    auto lla = (LPTHREAD_START_ROUTINE)GetProcAddress(GetModuleHandleW(L"kernel32.dll"), "LoadLibraryW");
    HANDLE t = CreateRemoteThread(proc, nullptr, 0, lla, mem, 0, nullptr);
    if (!t) return false;
    WaitForSingleObject(t, 15000);
    DWORD code = 0; GetExitCodeThread(t, &code);
    CloseHandle(t);
    VirtualFreeEx(proc, mem, 0, MEM_RELEASE);
    return code != 0;
}

int WINAPI wWinMain(HINSTANCE, HINSTANCE, LPWSTR args, int) {
    wchar_t self[MAX_PATH]; GetModuleFileNameW(nullptr, self, MAX_PATH);
    std::wstring dir = dirOf(self);
    std::wstring dll = newestDll(dir);
    std::wstring fl = findFl();
    if (dll.empty()) { MessageBoxW(nullptr, L"fllink_core.dll is missing next to FLLink.exe.", L"FLLink", MB_ICONERROR); return 1; }
    if (fl.empty()) { MessageBoxW(nullptr, L"FL Studio (FL64.exe) was not found.", L"FLLink", MB_ICONERROR); return 1; }
    std::wstring cmd = L"\"" + fl + L"\" " + args;
    STARTUPINFOW si = {sizeof si}; PROCESS_INFORMATION pi = {};
    std::vector<wchar_t> buf(cmd.begin(), cmd.end()); buf.push_back(0);
    if (!CreateProcessW(fl.c_str(), buf.data(), nullptr, nullptr, FALSE, 0, nullptr, dirOf(fl).c_str(), &si, &pi)) {
        MessageBoxW(nullptr, L"Could not start FL Studio.", L"FLLink", MB_ICONERROR); return 1;
    }
    WaitForInputIdle(pi.hProcess, 20000);
    bool ok = inject(pi.hProcess, dll);
    CloseHandle(pi.hThread); CloseHandle(pi.hProcess);
    if (!ok) MessageBoxW(nullptr, L"FL Studio started, but FLLink could not be loaded into it.", L"FLLink", MB_ICONWARNING);
    return ok ? 0 : 2;
}
