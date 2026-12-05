import { basicSetup, EditorView } from "codemirror";
import { Compartment, EditorState, Transaction } from "@codemirror/state";
import { indentUnit, StreamLanguage } from "@codemirror/language";
import { indentWithTab, isolateHistory, redo, redoDepth, undo, undoDepth } from "@codemirror/commands";
import { getSearchQuery, gotoLine, openSearchPanel, SearchQuery, setSearchQuery } from "@codemirror/search";
import { keymap } from "@codemirror/view";
import { oneDark } from "@codemirror/theme-one-dark";
import { python } from "@codemirror/lang-python";
import { javascript } from "@codemirror/lang-javascript";
import { markdown } from "@codemirror/lang-markdown";
import { json } from "@codemirror/lang-json";
import { shell } from "@codemirror/legacy-modes/mode/shell";

function language(name) {
  const suffix = name.toLowerCase().split(".").pop();
  if (suffix === "py") return [python(), indentUnit.of("    ")];
  if (suffix === "sh") return StreamLanguage.define(shell);
  if (suffix === "md") return markdown();
  if (suffix === "json") return json();
  if (["js", "mjs", "ts"].includes(suffix)) return javascript({ typescript: suffix === "ts" });
  return [];
}

export function mountEditor(parent, name, readOnly, options, onUpdate) {
  const syntax = new Compartment();
  const wrapping = new Compartment();
  const editor = new EditorView({
    parent,
    extensions: [
      basicSetup, oneDark, keymap.of([indentWithTab]), EditorState.tabSize.of(4), syntax.of(language(name)),
      wrapping.of(options.wrap ? EditorView.lineWrapping : []),
      EditorState.readOnly.of(readOnly), EditorView.editable.of(!readOnly),
      EditorView.contentAttributes.of({ "aria-label": "File contents", spellcheck: "false" }),
      EditorView.updateListener.of(({ state, docChanged }) => {
        const head = state.selection.main.head;
        const line = state.doc.lineAt(head);
        onUpdate({ line: line.number, column: head - line.from + 1, docChanged,
          canUndo: undoDepth(state) > 0, canRedo: redoDepth(state) > 0 });
      }),
    ],
  });
  editor.dom.addEventListener("input", event => {
    const field = event.target;
    if (!field.matches('.cm-search input:is([name="search"], [name="replace"])')) return;
    const current = getSearchQuery(editor.state);
    const query = new SearchQuery({ ...current, [field.name]: field.value });
    if (!query.eq(current)) editor.dispatch({ effects: setSearchQuery.of(query) });
  });
  return {
    get: () => editor.state.doc.toString(),
    document: () => editor.state.doc,
    set: text => editor.dispatch({
      changes: { from: 0, to: editor.state.doc.length, insert: text },
      selection: { anchor: 0 },
      annotations: [Transaction.addToHistory.of(false), isolateHistory.of("full")],
      scrollIntoView: true,
    }),
    setLanguage: name => editor.dispatch({ effects: syntax.reconfigure(language(name)) }),
    setWrap: enabled => editor.dispatch({ effects: wrapping.reconfigure(enabled ? EditorView.lineWrapping : []) }),
    measure: () => editor.requestMeasure(),
    find: () => openSearchPanel(editor),
    goto: () => gotoLine(editor),
    undo: () => undo(editor),
    redo: () => redo(editor),
    focus: () => editor.focus(),
    destroy: () => editor.destroy(),
  };
}
