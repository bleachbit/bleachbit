# Experimental wxPython GUI (alpha)

The wxPython interface and macOS support are both experimental.
The layout and workflows may change. The wx alpha shares its cleaning
engine and, by default, saved checks and preferences with GTK and the CLI.

## Trying the alpha

Start with a cache you recognize. Choose Preview and inspect the Files
tab. If a file should stay, select it, choose *Add to keep list*, and
preview again. Return to Overview to review all checked options, even
those hidden by a search. Clean permanently removes data.

When reporting a problem, include the version, operating system, steps
and what you expected to happen. *Help → System Information* masks the
username and home folder by default. Copy uses the report on screen.
Review filenames, command-line arguments and screenshots before sharing.

## Goals being prototyped

- Better support for Microsoft Windows
- First-class macOS support
- Accessibility for blind users on Windows (GTK 3 has long-standing gaps)
- Path off GTK 3 without yet jumping to GTK 4
- Smaller installers on Windows
- Multi-threaded worker (later: multi-process, and elevated headless
  worker so the GUI does not need to run elevated)

## Testing on Apple Silicon

Open the [macOS wx alpha builds](https://download.bleachbit.org/ci/#branch=wx-summary&frontend=wx&type=dmg)
and choose **macOS DMG (ARM64)** for the newest build. **Details** shows the
filename ending in `-macos-arm64.dmg` and its SHA-256 checksum. The app
includes Python and wxPython. No Homebrew installation is required.

If the public download is unavailable, open the latest successful
[macOS workflow run](https://github.com/bleachbit/bleachbit/actions/workflows/test_macos.yaml?query=branch%3Awx-summary).
The GitHub artifact requires signing in and expires after three days.

1. Double-click the downloaded DMG and drag BleachBit to Applications.
   In Finder, click the eject icon next to BleachBit in the sidebar.
2. Open BleachBit from Applications. These experimental builds have an
   ad hoc signature and are not notarized. If macOS cannot verify the
   developer, only proceed if you trust the build. See
   [Apple's instructions for Open Anyway](https://support.apple.com/en-us/102445).
3. Start with **Preview**. The app shares settings and cleaner selections
   with other BleachBit installations. Include the DMG filename and commit
   when reporting problems.

### Building the DMG locally

From the repository root on an Apple Silicon Mac with Python 3.13, the
Xcode Command Line Tools and GNU gettext on PATH, run

```sh
python3.13 -m venv build/package
source build/package/bin/activate
python3 -m pip install --only-binary=:all: -r macos/requirements.txt
make -C po local PYTHON="$(command -v python3)"
macos/build.sh
```

The script writes `dist/BleachBit.app` and
`dist/BleachBit-wx-<version>-macos-arm64.dmg`. It mounts the image
read-only, verifies the signature and resources, lists cleaners and briefly
opens the GUI with a temporary profile. The last check needs access to a
graphical session, including when building over SSH. The script does not
publish anything.

CI builds the DMG after the macOS tests pass on eligible pushes or manual
runs of `wx-summary` or `wx-gui-mvp` in `bleachbit/bleachbit`. A Linux job
uploads the DMG to R2 using the same secrets as the Windows builds. It compares
the public download byte for byte with the original before sharing the
link. Pull requests and forks skip packaging and deployment.

By default the job uses `macos-latest`. Maintainers can set the repository
Actions variables `MACOS_PUSH_ACTOR` (GitHub login) and `MACOS_PUSH_RUNNER`
(a custom runner label) for that maintainer's pushes to `wx-gui-mvp`.
The dedicated Mac's pre-job hook only accepts that branch. Pushes to
`wx-summary`, pull requests and manual runs use GitHub-hosted Macs. If the local
Mac is offline, start a manual run or unset `MACOS_PUSH_RUNNER` before
the next push. Runner routing alone cannot protect a public repository's
self-hosted runner. Restrict access independently of the checked-out code.

## Running from source

```
python3 bleachbit-wx.py
```

Requires `wxPython >= 4.2` in addition to the usual BleachBit
dependencies.  Windows builds bundle wxPython 4.4.0 (wxWidgets 3.4.0).

On Debian/Ubuntu:

```
sudo apt install python3-wxgtk4.0
```

Or via pip:

```
pip install wxPython
```

### Running from source on macOS

After installing the dependencies, run `make run-wx` from the checkout.
This opens `build/macos/BleachBit Source.app`. It uses `.venv/bin/python`
if present, otherwise `python3`. To choose another interpreter, run
`make run-wx PYTHON=/path/to/python`.

The development app has its own ID, `org.bleachbit.BleachBit.wx.dev`.
Quit with Command-Q and reopen it in Finder to try source changes.
Run `make run-wx` again if you move the checkout or change interpreters.
The app depends on this checkout. Use the packaged build for distribution.

The launcher keeps preferences in `build/macos/dev-settings` by default.
**Clean still affects real files.** Use Preview to review the scope.

### macOS permission requests

Preview, Clean and the Cookies page in Preferences can request access to
protected files. When running from source the request may name Python.
If you are unsure what an alert is asking for, you can decline. Some files
may then be missing from the results. To review folder access later, see
[Apple's guide to Files and Folders permissions](https://support.apple.com/guide/mac-help/control-access-to-files-and-folders-on-mac-mchld5a35146/mac).

## File layout

```
bleachbit-wx.py                 # launcher (top level)
bleachbit/GUIwx/
    __init__.py
    Accessibility.py            # screen reader names, descriptions, NoticeBar
    App.py                      # wx.App entry point
    Dialogs.py                  # delete/warning confirmations (GuiBasic counterparts)
    MainFrame.py                # main window, native tree, files, and log
    Overview.py                 # selection, descriptions, and run summary
    LoaderThread.py             # threads bleachbit.Cleaner.register_cleaners
    PreferencesDialog.py        # preferences: the seven pages of the GTK dialog
    Results.py                  # compact, per-run file details
    WorkerThread.py             # threads bleachbit.Worker.Worker
```

The existing GTK modules (`GuiApplication.py`, `GuiWindow.py`, etc.)
are untouched.

## Architecture

- wx reuses the existing `Cleaner`, `CleanerML`, `Options`, and `Worker`
  modules. Its `WorkerThread` passes a `result_callback` to `Worker`.
  Each visible command result is collected on the worker thread. The
  default worker still emits plain text and supports `append_row`.
- `Results` holds a path, action, raw size, and reference to a shared
  cleaner and option for each record. The main thread takes the list
  once at completion, including partial results on abort or failure.
  This uses memory proportional to the number of results. No file
  listing is saved to disk. The virtual list formats sizes as needed.
- `WorkerThread.WxUIProxy` delivers progress, diagnostics, and the
  final summary in batches via `wx.CallAfter`. Ordinary file records
  require no GUI callbacks.
- `LoaderThread` drains `Cleaner.register_cleaners()` on a background
  thread so the UI remains responsive while CleanerML and Winapp2.ini
  cleaners are loaded.  Progress messages are forwarded to the status
  bar via `wx.CallAfter`.
- `MainFrame._start_worker()` creates a `WorkerThread`, which is the
  only thing the front-end needs to swap out later to move the worker
  into a subprocess (elevated or not).

## Main window

The cleaner tree is the only checklist. Search for cleaners and options,
or use *Find caches* and *Find cookies* as starting points. These searches
leave all checkboxes unchanged. *Quick select* replaces the checks
matching the current search using known option IDs for caches, temporary
files, and vacuuming. Hidden checks stay as they were. With no search,
it replaces the selection across all cleaners. It excludes protected
options and is disabled if there are no matching quick choices.
Some cleaners use the same ID for conversations and diagnostic
logs, so users select logs manually. Review the selection before cleaning.

A cleaner's checkbox and context menu apply only to options visible
under that cleaner. Searching for Cache and checking a browser leaves
hidden cookies alone. Clear the search to change the whole group.
A partially checked group shows its selection count in the native row
text.
Preview and Clean include previously checked options hidden by a search.
*Deselect All* clears all checks, including hidden ones, and discards the
previous preview. Preview and Clean are disabled when nothing is checked.
Searching expands the matching cleaners. Clearing the search restores
the groups that were expanded before the search.

- **Overview** names the checked options by cleaner, including checks
  hidden by search. It explains the highlighted option separately. After
  a run it shows totals and the tree shows per-cleaner and per-option
  sizes. Item counts include folders. Special operations can remove
  data such as cookies from a database without deleting the file or
  freeing any disk space.
  Changing the selection or keep list replaces the old prediction
  with a reminder to preview again. *View all files* opens the original
  run without another scan.
- **Files** uses the full width for a virtual `wx.ListCtrl` with Name,
  Folder, Size, Action, Cleaner, and Option columns. Select one row to see
  the full path or several to see how many rows the file actions affect.
  Returning to Overview restores
  the same tree. Click a heading to sort and click it again to reverse
  the order. Size sorting is numeric. Search
  and sort clear the row selection to avoid acting on a different path.
  A row represents an action. For example, a path on the keep list may
  appear as *Skip* and contributes zero to the deletion count. When a
  folder scan finds a kept file, its parent folders also show *Skip*. If two
  cleaners target the same file for deletion, the preview credits the
  first one and marks the second *Already counted*. Both remain
  searchable. Copy and
  keep-list actions are available as buttons and in the context menu.
  - *Copy path* copies one path per line. Names with control characters
    or undecodable bytes are quoted and escaped in the list and on the
    clipboard. File actions and the keep list use the original path.
  - *Open file location* opens one containing folder. Finder and
    Explorer also reveal a single selected file. This action is disabled
    when the selection spans multiple folders.
  - *Add to keep list* — add the selected files
    and folders. Do this in Preview before cleaning. If a path has
    disappeared or is inaccessible, BleachBit warns you and adds only
    the paths it could identify.
  - *Uncheck option: \<Cleaner\> — \<Option\>* — one entry per
    distinct `(cleaner_id, option_id)` across the selection; toggles
    the matching tree checkbox off and persists via `set_tree`.
- **Log** holds messages, errors, and totals. Worker diagnostics are
  delivered in batches. The widget renders up to 5,000 matching entries
  on demand. Search includes entries beyond the display limit. Use Files
  for individual actions and paths.

Files and Log have independent searches. File search matches the path,
cleaner, option, or action. Large searches run on a background thread.
A new query, sort, or run cancels the previous search and discards late
results. *Errors only* affects only the Log. A new run clears both
searches and *Errors only* so current messages are visible. When no
messages match, the Log explains why it is empty. File search and row selection
never limit the scope of the main Clean action. *Shred selected files…*
always opens a separate review, even in expert mode. It requires a
current, complete preview of ordinary files marked for deletion. The
shortcut is unavailable for folders, protected options, skipped files,
and operations that change only part of a file.

Files labels partial results after an abort, error, or failure. If Clean
would run the same options after an incomplete preview, the normal
confirmation explains that more files may be affected.

## Persistence and preferences

- Checkbox state in the cleaner tree is persisted to
  `Options.set_tree(cleaner_id, option_id, value)` on every change and
  restored from `Options.get_tree()` when the tree is populated.  This
  is the same `[tree]` section used by the GTK UI, so selections
  carry across both front-ends.
- `File → Preferences…` (Command+, on macOS) opens `PreferencesDialog`, which has the
  pages of the GTK dialog (`bleachbit/GuiPreferences.py`) in the same
  order, as `wx.Notebook` tabs.  The options are the same `Options`
  keys, so a choice made in one front-end carries over to the other.
  Strings reuse the GTK msgids (including `pgettext` contexts such as
  `_p('button', 'Add')`), so existing translations apply.
  - **General** has three groups, as in GTK:
    - *Cleaning*: `shred`, `exit_done`, `delete_confirmation` (enabled
      only in expert mode), a *Reset warning confirmations* button
      (expert mode only), `auto_hide`, `units_iec`.
    - *Interface*: `remember_geometry` and, when wxPython has
      `wx.App.SetAppearance` (wxPython 4.3 / wxWidgets 3.3), `dark_mode`.
    - *Integration and advanced* includes `debug`, `expert_mode` and
      KDE integration for unprivileged users on Linux and BSD.
  - **Updates** (when `online_update_notification_enabled` outside macOS):
    `check_online_updates`, with `check_beta` and, on Windows,
    `update_winapp2` indented below it and enabled only while it is
    checked.  The wx front-end does not check for updates itself yet;
    these settings are shared with the GTK front-end.
  - **Languages**: see *Interface language* below.
  - **Cookies**: the cookie keep list (see *Cookies to keep* below).
  - **Keep list** and **Custom** edit `Options.whitelist_paths` and
    `Options.custom_paths`.  Adding a path already in either list, or
    adding or removing a path, shows a notice. Select an entry to read
    or copy its full path. *System → Custom* includes folder contents.
    Adding a protected path
    (`bleachbit.ProtectedPath`) to Custom needs expert mode and a
    confirmation, which can be remembered, as in GTK.
  - **Drives** edits the `shred_drives` list: one writable folder per
    drive whose empty space the *Free disk space* option wipes.
- The GTK options `win10_theme` and `use_fontconfig_backend` only
  affect GTK rendering on Windows, so the wx dialog does not show them.
- OK applies edits across all tabs (`PreferencesDialog.commit`).
  Cancel or Escape discards them, including changes to warning
  confirmations and the paths to keep or delete.
  `debug` sets the log level, `kde_shred_menu_option` installs the KDE service menu,
  `dark_mode` changes the appearance, and `auto_hide` reloads the
  cleaner tree.  If the KDE service menu cannot be added or removed,
  the main window shows the error and the option keeps its old value.
  While the dialog is open, dependent controls follow
  the checkboxes (e.g. checking *Expert mode* enables *Confirm before
  delete*). Saving new cleaning settings marks the last preview out of date.
  Opening and closing Preferences without edits preserves the estimate.
- Notices appear in a `NoticeBar` at the top of the dialog, the
  counterpart of the GTK info bar.
- Highlight or check a supported Cookies option to see *Manage cookies
  to keep…* in Overview. *System → Custom* offers *Manage custom paths…*.
  Both shortcuts also appear in the tree's context menu. An empty
  Custom list alone cannot start Clean. When Custom is included, the
  confirmation lists the configured paths and warns about folder contents.
- *Hide irrelevant cleaners* (`auto_hide`) controls whether
  `LoaderThread` hides cleaners whose `auto_hide()` reports nothing to
  clean.  As in GTK, a cleaner with a checked option is never hidden;
  `_populate_tree` checks this again, in case an option was checked
  after the loader read it.
  On macOS the list keeps System and cleaners targeting protected
  locations such as Downloads or app containers visible without scanning
  them. A preview or clean can still prompt for access to those locations.
- *Exit after cleaning* (`exit_done`) closes the window after a successful
  clean. Previews and partial results stay open for review.
- *Remember window geometry*: the window position, size and maximized
  state are saved to `window_x`, `window_y`, `window_width`,
  `window_height` and `window_maximized` on close, and restored at
  startup when the option is on and the saved corner is on a connected
  display.  A maximized window saves the size it is restored to, not
  its maximized size.  A window that starts maximized keeps the saved
  size until it is maximized, because wxGTK reports other sizes before
  then, such as the saved size plus the window frame.  The wx window
  has no full screen mode, so `window_fullscreen` is left alone.
- *Dark mode*: `PreferencesDialog.apply_appearance` maps `dark_mode` to
  `wx.App.SetAppearance` (`Dark`; otherwise the system default).  On
  GTK and macOS it applies at once.  On Windows, wx dark mode applies
  to windows created afterwards, so `App.OnInit` applies it before the
  main window is created, and changing it shows *Restart BleachBit for
  full effect.*

## Cookies to keep

The **Cookies** page is the counterpart of `GuiCookie.CookieManagerPane`.
It lists the cookie hosts found in the browsers
(`Cookie.list_unique_cookies`) plus those already kept, and saves the
checked hosts to the same JSON keep list (`Cookie.COOKIE_KEEP_LIST_FILENAME`
in the options directory) on OK. A temporary file replaces the old
one only after a successful write. If saving fails, Preferences shows
the error and keeps the edits available for retry or cancellation.
The previous list and other settings stay unchanged. Finding hosts
opens every browser cookie database, so it runs on a background thread
the first time the page is shown, with a *Loading cookies…* label.
One checkbox covers a domain and its subdomains. A leading dot and
differences in case no longer create duplicate entries. Space toggles
the highlighted host. Search and *Show Selected* narrow the list for
*Select visible* and *Deselect visible*. If the keep list cannot be read,
the page explains the problem and disables editing.

## Warnings and expert mode

Cookie options have a short *May sign you out* note. **Before you clean**
groups consequences for the checked options, including any hidden by
search. The final delete confirmation names the requested cleaners and
options, flags an out-of-date preview and explains the scope of Clean
from Files. Long selections or warnings appear in Details. On macOS
the list opens expanded in a scrollable box to keep Cancel within reach.
Short warnings stay visible.

- Turning on *Expert mode* in Preferences still asks for confirmation.
- Options with a cleaner warning are marked *Expert only*. Without
  expert mode, checking them is refused with a notice. Saved checks
  remain available for Preview. Clean is disabled if all checks are
  protected. With a mix of options the confirmation lists protected
  checks separately, and Clean skips them and logs why.
- In expert mode, the option stays unchecked during inline review.
  **Ctrl+I** focuses *Leave unchecked*. Only *Enable anyway* checks the
  option. *Skip remaining* dismisses the rest of a group. *Remember my
  choice* applies to the current option. *Reset warning confirmations*
  in Preferences clears remembered choices.
- Only experts can turn off the delete confirmation. Cancelling a clean
  or shred leaves the confirmation setting unchanged. *Clean only* can
  bypass the checkbox. For an unchecked protected option without a
  remembered approval it still requires one confirmation with the
  warning, even when routine confirmations are off.
- After the first cleaner load, the Log shows the GTK startup notices
  when checked options need expert mode, or when the delete
  confirmation is off without expert mode.

## Unreadable settings

If the settings file could not be read, cleaning and shredding pause
even when an expert has turned off deletion confirmations. Cancel
leaves the file alone. Reset settings moves it aside and restores
defaults without starting a clean. Clean for now allows cleaning for
this session and preserves the file for repair. Regular previews
remain available.

## Interface language

`Preferences → Languages` chooses the language of the BleachBit interface.

- The **BleachBit interface language** section has an
  *Auto-detect language* checkbox (on by default) and, indented below
  it, a *Language:* dropdown.  The dropdown is disabled while
  auto-detect is on.
- On Linux and BSD, a **Language files to keep when cleaning
  applications** section follows, as in GTK: a
  `wx.dataview.DataViewListCtrl` (the native, accessible `GtkTreeView`
  on Linux) with *Keep*, *Code* and *Name* columns. OK applies any
  changed checkboxes via `Options.set_language`. Windows and macOS have no
  localizations cleaner and omit this section.
- The dropdown lists every language that has a compiled translation
  in `locale_dir`, plus `en` and `en_US`, as *Native name (code)*,
  for example `中文 (zh_TW)` or `United States English (en_US)`.  It
  shows the language in use now, and is updated when auto-detect is
  toggled, so it never shows a forced language that no longer applies.
- OK saves the same `[bleachbit]` options as GTK. Automatic detection
  sets `auto_detect_lang` and clears `forced_language`. With detection
  off, `forced_language` stores the code selected in the dropdown.
- A notice explains that a restart is needed for the full interface.
  After OK, the cleaner tree reloads so
  cleaner and option names use the new language (the main window
  calls `_reload_cleaners`, the counterpart of the GTK
  `cb_refresh_operations`).  The reload is skipped while cleaners are
  still loading or a preview or clean is running.  While cleaners load,
  `backends` is cleared and rebuilt, so Preview, Clean and the tree's
  *Preview only* / *Clean only* menu items are unavailable,
  `_start_worker` refuses to run cleaners, and options in the tree
  cannot be checked (a notice says cleaners are loading; unchecking
  still works). Shredding waits for the loader. Menus, buttons and the
  rest of the window change language after a restart.
- The language is applied at startup by
  `bleachbit.Language.setup_translation()`, which reads
  `get_active_language_code()`.  The portable build stores the
  options in `BleachBit.ini` next to `bleachbit-wx.exe`.

To test it, open **Preferences → Languages**, uncheck
*Auto-detect language*, pick a language (for example
`United States English (en_US)`), close the dialog, and check that the cleaner
names in the tree change.  Restart BleachBit to see the whole window
in the new language, then check *Auto-detect language* again to go
back to the system language.

## Shredding arbitrary files or folders

`File → Shred files…` opens a multi-select `wx.FileDialog`.
`File → Shred folders…` opens one multi-select `wx.DirDialog`.
Cancel exits either picker without submitting any paths. Both use
the same cleaner as the GTK UI and CLI:

```python
Cleaner.backends['_gui'] = Cleaner.create_simple_cleaner(paths)
self._start_worker(really_delete=True, operations={'_gui': ['files']})
```

When confirmation is enabled, wx first runs a preview on the worker
thread. A resizable dialog shows the full list of paths and actions,
including folder contents, even when Files is filtered. Selecting a row
shows its complete path in a read-only field for inspection and copying.
The confirmation covers the full operation. Cancel is the default.
A failed, aborted, or empty preview never starts deletion.
Only expert mode can turn off the preview and confirmation with
`delete_confirmation`.

## Interrupted disk wipes

After the initial cleaner load, wx scans the configured drives in the
background for files left by an interrupted wipe. The scan skips
command-line shreds and automatic exits. If the window is idle when
the scan finds a match, Overview offers *Preview wipe files* and
*Dismiss* without opening a startup dialog. The offer stays available
while browsing cleaners and steps aside for a protected option or
running worker. Deleting these files always requires a separate
confirmation, including in expert mode.

## Aborting a long-running operation

The checklist is disabled while work is running. Overview names the
options in the current run, including for a single-option operation.
Closing the window cancels a preview without a dialog. During cleaning,
wx asks whether to abort and exit. **Abort** replaces the action buttons
while the worker runs. It stops further work at the next checkpoint.
Data already removed stays deleted. The worker
checks for cancellation before starting a command and during the
2-second yield inside `Wipe.wipe_path` used for `system.empty_space`,
so pressing Abort during a free-space wipe causes the wipe to stop
and clean up its temporary files at the next checkpoint (up to a
couple of seconds later).  The temporary files have an `atexit` hook
as a safety net even if the process is killed outright.

## Known alpha limitations

- The wx front-end does not check for software updates; the Updates
  page only edits the shared settings.
- The Cookies list is a `wx.ListCtrl`, which is native (and read by
  NVDA as checkable items) on Windows but generic on GTK.
- Chaff generator is not wired up.
- wx shares the gettext catalog with GTK. New wx labels without a
  translation appear in English, even when other controls use the
  selected language. Shortcuts are defined with `wx.AcceleratorTable`
  and menu labels.

## Accessibility

The wx front-end aims to be usable by blind users via screen readers
(NVDA / Narrator on Windows, Orca on Linux):

- Every interactive control has either a visible label or an
  accessible name set via `SetName`, including the gauge, status
  text, file list, log, tree, and search boxes.
- On Windows, `SetName` does not change the MSAA name of a *native*
  control (a list, edit box or list box), and a tooltip is not its
  MSAA description.  `Accessibility.set_accessible_name`,
  `set_accessible_description` and `set_tooltip` attach a small
  `wx.Accessible` that answers only the name or description; role,
  state and children still come from the system.  The Preferences
  dialog uses them for every new control: lists are named after their
  page and described by the page's notice, and every tooltip is also
  the description, so NVDA reads it when the control gets focus.
- Checkboxes are the exception.  In dark mode wx draws checkboxes
  itself (`BS_OWNERDRAW`), which the system reports as a *push button*
  with no checked state; wx's own accessible object corrects that, but
  `SetAccessible` replaces it.  So the `wx.Accessible` above reports
  the checkbox role and its checked, unavailable and focused state
  for every `wx.CheckBox`.  Use a `wx.CheckBox`, not a
  `wx.ToggleButton`, for on/off settings.
- `Accessibility.NoticeBar` (a `wx.InfoBar`) is an MSAA *alert* named
  after its message and raises `EVENT_SYSTEM_ALERT` when it shows one,
  so NVDA speaks the notice without moving the focus.  The main window
  and the Preferences dialog use it for the GTK info bar messages.
  On Windows, wxPython 4.4 raises the alert itself. BleachBit raises it
  on older versions. Rapid repeats extend the timeout without another
  announcement. Tab goes to the close button, named after its tooltip
  (*Hide this notification message.*). If the button has focus when the
  bar hides, focus moves to the next control.
- Option groups are `wx.StaticBox`es whose controls are their
  children, so NVDA announces the group name.  Confirmation dialogs are
  `wx.RichMessageDialog`s, which are native task dialogs on Windows.
  They use relabelled OK/Cancel buttons (e.g. *Delete* / *Cancel*)
  rather than Yes/No, with Cancel as the default, so Escape cancels.
- Checkable lists use native checkboxes where NVDA runs: the Cookies
  list is a `wx.ListCtrl` with `EnableCheckBoxes`, whose rows NVDA
  reads as checkable items.  (A generic `DataViewListCtrl` toggle only
  appears in the row description.)
- Buttons (Preview, Clean, Abort) have tooltips that name their
  keyboard shortcut.
- Tab and Shift+Tab move focus into and out of every control,
  including the cleaner tree and the Files list.  On Windows the
  tree hands Tab back to standard navigation (the generic
  `DataViewCtrl` would otherwise use it to move between cells), and
  the Files list sits on a `wx.Panel` notebook page so Tab can
  leave it.
- Shift+F10 and the Menu key open the context menu of the focused
  cleaner tree item or the selected file rows, like a right-click,
  next to the focused row.  Both controls handle the keyboard
  `wx.EVT_CONTEXT_MENU` (the one whose position is
  `wx.DefaultPosition`).
- Space toggles the highlighted cleaner or option in the tree.
- Global keyboard shortcuts (see `MainFrame._build_accelerators`). On
  macOS use Command for Ctrl and Return for Enter.
  - **F5** — Preview
  - **Ctrl+Enter** — Clean
  - **Esc** — Abort
  - **Ctrl+F** selects the search text on the current tab. On Overview
    it searches cleaners and options.
  - **Ctrl+I** focuses Overview to read the summary and description
  - **Ctrl+L** — focus the tree search
- Menu shortcuts: **Ctrl+Q** Exit, **Ctrl+,** Preferences,
  **Ctrl+Shift+F** Shred files, **Ctrl+Shift+D** Shred folders,
  **F1** About.

### Tree control

The cleaner/option tree is a `wx.dataview.DataViewCtrl` driven by a
custom `wx.dataview.PyDataViewModel` (`_CleanerTreeModel` in
`bleachbit/GUIwx/MainFrame.py`).  Two columns: a
`DataViewToggleRenderer` for the checkbox and a
`DataViewTextRenderer` for the cleaner / option label.

Why this control rather than `wx.lib.agw.customtreectrl.CustomTreeCtrl`
or `wx.TreeCtrl`:

- `CustomTreeCtrl` is owner-drawn and does **not** expose itself to
  MSAA/UIA on Windows, so screen readers cannot read individual rows
  or announce check state.
- `wx.TreeCtrl.EnableCheckBoxes` (the native checkbox path added in
  wxWidgets 3.1.5) is **not** bound in wxPython 4.2.3 Phoenix at the
  time of writing, so the native-checkbox approach is unavailable.
- `DataViewCtrl` maps to a native UIA Grid on Windows; a toggle
  column exposes the *Toggle* pattern, so NVDA/JAWS/Narrator
  announce the per-row check state and the space bar toggles it.
  This is the actual accessibility win for blind users.

The model holds no check state of its own: `GetValue` reads from
`Options.get_tree(cleaner_id, option_id)` and `SetValue` writes via
`Options.set_tree(...)`, the same `[tree]` section the GTK UI uses.
Cascading parent <-> children semantics live in `SetValue` and
`GetAttr` (a partially-checked cleaner row is rendered bold).
Filtering is implemented in the model: `set_filter` updates the
substring needle and calls `Cleared()`, after which the view asks
the model again for visible children.

## Smoke test

```
python3 - <<'PY'
import sys, wx
sys.path.insert(0, '.')
from bleachbit.GUIwx.App import BleachBitWxApp
app = BleachBitWxApp(False)
wx.CallLater(2000, wx.GetApp().ExitMainLoop)
app.MainLoop()
PY
```
