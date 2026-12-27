import { createServer } from "node:http";
import { page } from "./page.mjs";

const notes = [];
createServer(async (req, res) => {
  if (req.method === "POST" && req.url === "/notes") {
    let body = "";
    for await (const chunk of req) body += chunk;
    const text = new URLSearchParams(body).get("text")?.trim();
    if (text) notes.push(text);
    res.writeHead(303, { location: "/" }).end();
    return;
  }
  res.writeHead(200, { "content-type": "text/html; charset=utf-8" }).end(page(notes));
}).listen(Number(process.env.PORT ?? 3000), "127.0.0.1");
