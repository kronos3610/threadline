# Changelog

## 0.2.1

- Bundle the analyzer and review from Threadline 0.2.0b8.

- Add **Mark reviewed** and **Undo** under a method's name. The record, with your Git user name and
  the date, is kept in `.threadline/reviews.json` in the workspace and stops counting when the method's
  code, calls, or effects change. `threadline coverage` reports the reviewed share.
- Add a **Review plan** page that orders reading by endpoint or command, with functions that write to a
  database, the network, or files first, and a **Next unreviewed →** step on each method.
- In **Review Git Changes**, mark the lines of a method that changed since the baseline.

## 0.2.0

- Bundle the analyzer and review from Threadline 0.2.0b7: a tonal dark design that follows your VS Code theme,
  endpoints grouped by file, command and task cards, a module browser with a folder tree, previous and next
  method in the file, and Called by and Calls menus whose counts agree with the method summary.
- Show a **Threadline** item in the status bar whenever a Python file is active, so a review is one click
  away before you have opened one.
- Show the editor button and right-click item only on Python files. The commands still work from the
  Command Palette anywhere.
- Rename **Open Review** to **Review Function at Cursor**.
- Let **Review Workspace** start on the first page the project has (endpoints, then commands, then modules)
  instead of always on modules.
- Keep the view tabs visible above the review in a narrow panel; the rest of the sidebar opens from the menu button.
- Add a **Get started with Threadline** walkthrough.

## 0.1.1

- Link the Marketplace listing and fill in the extension's metadata.

## 0.1.0

- First preview: review the function at the cursor, the workspace, or Git changes inside VS Code, with
  source jumps, refresh on save, and HTML export.
