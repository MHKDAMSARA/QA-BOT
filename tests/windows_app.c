/*
 * A small Windows program with known faults, for the tests of the Windows (Wine) test
 * machine. It is the same contact book as tests/desktop_app.py: a Name field, an Email
 * field and three buttons. Two faults are put in on purpose:
 *
 *   1. "Save" takes the form with every field empty: it shows "Saved." and no error.
 *   2. "Help" makes the program stop at once, like a crash.
 *
 * Everything else works. QA Bot must find exactly these two faults.
 * Built by tests/test_lab.py with mingw-w64 in Docker:
 *   x86_64-w64-mingw32-gcc -mwindows -O2 -o contact.exe windows_app.c
 */
#include <windows.h>

enum { ID_NAME = 101, ID_EMAIL, ID_STATUS, ID_SAVE, ID_CLEAR, ID_HELP };

static HFONT font;

static HWND add(HWND parent, const char *kind, const char *text, DWORD style, int x, int y, int w, int h, int id)
{
    HWND item = CreateWindowExA(0, kind, text, WS_CHILD | WS_VISIBLE | style, x, y, w, h, parent,
                                (HMENU)(INT_PTR)id, GetModuleHandleA(NULL), NULL);
    SendMessageA(item, WM_SETFONT, (WPARAM)font, TRUE);
    return item;
}

static LRESULT CALLBACK on_message(HWND window, UINT message, WPARAM w, LPARAM l)
{
    switch (message) {
    case WM_CREATE:
        add(window, "STATIC", "Name:", SS_RIGHT, 20, 28, 110, 34, 0);
        add(window, "EDIT", "", WS_BORDER | ES_AUTOHSCROLL, 150, 24, 360, 38, ID_NAME);
        add(window, "STATIC", "Email:", SS_RIGHT, 20, 92, 110, 34, 0);
        add(window, "EDIT", "", WS_BORDER | ES_AUTOHSCROLL, 150, 88, 360, 38, ID_EMAIL);
        add(window, "STATIC", "", SS_CENTER, 20, 150, 560, 34, ID_STATUS);
        add(window, "BUTTON", "Save", BS_PUSHBUTTON, 40, 210, 130, 46, ID_SAVE);
        add(window, "BUTTON", "Clear", BS_PUSHBUTTON, 230, 210, 130, 46, ID_CLEAR);
        add(window, "BUTTON", "Help", BS_PUSHBUTTON, 420, 210, 130, 46, ID_HELP);
        return 0;
    case WM_COMMAND:
        switch (LOWORD(w)) {
        case ID_SAVE:
            SetDlgItemTextA(window, ID_STATUS, "Saved."); /* fault 1: the empty fields are not checked */
            return 0;
        case ID_CLEAR:
            SetDlgItemTextA(window, ID_NAME, "");
            SetDlgItemTextA(window, ID_EMAIL, "");
            SetDlgItemTextA(window, ID_STATUS, "");
            return 0;
        case ID_HELP:
            ExitProcess(3); /* fault 2: the program stops at once */
        }
        break;
    case WM_DESTROY:
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcA(window, message, w, l);
}

int WINAPI WinMain(HINSTANCE instance, HINSTANCE previous, LPSTR command, int show)
{
    (void)previous;
    (void)command;
    font = CreateFontA(-24, 0, 0, 0, FW_NORMAL, 0, 0, 0, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, "Tahoma");
    WNDCLASSA kind = {0};
    kind.lpfnWndProc = on_message;
    kind.hInstance = instance;
    kind.hCursor = LoadCursor(NULL, IDC_ARROW);
    kind.hbrBackground = (HBRUSH)(COLOR_BTNFACE + 1);
    kind.lpszClassName = "ContactBook";
    RegisterClassA(&kind);
    HWND window = CreateWindowExA(0, "ContactBook", "Contact book", WS_OVERLAPPEDWINDOW, 60, 60, 640, 360,
                                  NULL, NULL, instance, NULL);
    ShowWindow(window, show);
    UpdateWindow(window);
    MSG message;
    while (GetMessageA(&message, NULL, 0, 0) > 0) {
        TranslateMessage(&message);
        DispatchMessageA(&message);
    }
    return 0;
}
