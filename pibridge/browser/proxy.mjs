// Local port bridge: Chromium binds its CDP endpoint to 127.0.0.1 inside this container;
// the bridge container connects over the docker network to this listener.
import net from "node:net";
const listenPort = Number(process.env.PI_BROWSER_PROXY_PORT || 9222);
const targetPort = Number(process.env.PI_BROWSER_CDP_PORT || 9224);
net.createServer((client) => {
  const upstream = net.connect(targetPort, "127.0.0.1");
  client.pipe(upstream);
  upstream.pipe(client);
  client.on("error", () => upstream.destroy());
  upstream.on("error", () => client.destroy());
}).listen(listenPort, "0.0.0.0", () => {
  console.log(JSON.stringify({ service: "pi-browser-proxy", listen: listenPort, target: targetPort }));
});
