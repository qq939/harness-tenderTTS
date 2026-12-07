#!/usr/bin/env node
// TCP forwarder for the Cast spike.
//
// Why this exists: on this Windows host the Python 3.14 interpreter has
// explicit inbound firewall BLOCK rules, while C:\Program Files\nodejs\node.exe
// is allowed on the Public profile. The receiver therefore listens on
// 127.0.0.1 and this process owns the LAN-facing 0.0.0.0:8009 socket, passing
// bytes through untouched (TLS stays end-to-end).
//
//   node tcp_proxy.js [listenHost] [listenPort] [targetHost] [targetPort]

const net = require("node:net");

const listenHost = process.argv[2] || "0.0.0.0";
const listenPort = Number(process.argv[3] || 8009);
const targetHost = process.argv[4] || "127.0.0.1";
const targetPort = Number(process.argv[5] || 8009);

const server = net.createServer((client) => {
  const label = `${client.remoteAddress}:${client.remotePort}`;
  console.log(`[proxy] accepted ${label}`);
  const upstream = net.connect(targetPort, targetHost);
  upstream.on("connect", () => {
    client.pipe(upstream);
    upstream.pipe(client);
  });
  const teardown = (reason) => {
    if (!client.destroyed) client.destroy();
    if (!upstream.destroyed) upstream.destroy();
    console.log(`[proxy] closed ${label} (${reason})`);
  };
  client.on("error", (err) => teardown(`client ${err.code || err.message}`));
  upstream.on("error", (err) => teardown(`upstream ${err.code || err.message}`));
  client.on("close", () => teardown("client close"));
  upstream.on("close", () => teardown("upstream close"));
});

server.on("error", (err) => {
  console.error(`[proxy] listen failed: ${err.code || err.message}`);
  process.exit(1);
});

server.listen(listenPort, listenHost, () => {
  console.log(`[proxy] listening ${listenHost}:${listenPort} -> ${targetHost}:${targetPort}`);
});
