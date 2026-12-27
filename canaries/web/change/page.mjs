export const escape = (s) => s.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

export const page = (notes) => `<!doctype html><html lang="en"><meta name="viewport" content="width=device-width">
<title>Notes</title><style>body{font:16px system-ui;margin:2rem auto;max-width:36rem;padding:0 1rem}li{overflow-wrap:anywhere}</style>
<h1>Notes (${notes.length})</h1>
<form method="post" action="/notes"><label>New note <input name="text" required></label> <button>Add</button></form>
${notes.length ? `<ul>${notes.map((n) => `<li>${escape(n)}</li>`).join("")}</ul>` : "<p>No notes yet. Add your first one.</p>"}
</html>`;
