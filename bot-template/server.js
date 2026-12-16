"use strict";

const http = require("node:http");
const TelegramBot = require("node-telegram-bot-api");
const data = require("./data.json");

if (data.token !== "${TELEGRAM_BOT_TOKEN}") {
  throw new Error("data.json token must reference TELEGRAM_BOT_TOKEN");
}
const token = process.env.TELEGRAM_BOT_TOKEN;
if (!token) throw new Error("TELEGRAM_BOT_TOKEN is required");
if (!Number.isSafeInteger(Number(data.id)) || Number(data.id) <= 0) {
  throw new Error("data.json id must contain the bot creator ID");
}
const host = new URL(data.host).origin;
const bot = new TelegramBot(token, { polling: true });

bot.onText(/^\/start(?:\s|$)/, async (message) => {
  const isOwner = String(message.from?.id) === String(data.id);
  const text = isOwner
    ? `البوت يعمل.\nمعرّف المالك: ${data.id}\nرابط الخدمة: ${host}`
    : "مرحبًا! البوت يعمل.";
  await bot.sendMessage(message.chat.id, text);
});

bot.on("polling_error", (error) => {
  console.error("Telegram polling error:", error?.code || "unknown");
});

const server = http.createServer((request, response) => {
  if (request.url === "/health") {
    response.writeHead(200, { "content-type": "application/json; charset=utf-8" });
    response.end(JSON.stringify({ ok: true, service: host }));
    return;
  }
  response.writeHead(200, { "content-type": "text/plain; charset=utf-8" });
  response.end("VidLynx child bot is running.");
});
server.listen(Number(process.env.PORT || 3000), "0.0.0.0");

const shutdown = () => {
  bot.stopPolling();
  server.close(() => process.exit(0));
};
process.once("SIGINT", shutdown);
process.once("SIGTERM", shutdown);
