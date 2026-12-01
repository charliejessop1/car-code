# Reaching the server from the phone

car-code listens on `127.0.0.1:8765` by default. The phone needs an HTTPS URL that reaches that
port. Anyone who can reach the server and holds the token can make Claude Code run commands on
your computer, so prefer a private network.

## Tailscale (recommended)

1. Install Tailscale on the computer and on the phone, and sign in to the same tailnet.
2. On the computer:

   ```bash
   tailscale serve --bg 8765
   tailscale serve status        # shows https://<machine>.<tailnet>.ts.net
   ```

3. In the app, enter that URL and the token from `car-code token`.

The server is only reachable from devices on your tailnet. Keep Tailscale connected on the phone
while you drive.

## Cloudflare Tunnel with Access

Use this if you already run a Cloudflare Tunnel.

1. Add a public hostname to the tunnel, for example `car-code.example.com` →
   `http://localhost:8765`.
2. Protect the hostname with a Cloudflare Access application, for example with an email policy
   for yourself.
3. In the app, enter `https://car-code.example.com` and the token, and turn on **Behind
   Cloudflare Access**. Saving opens the Access login in a WebView. The app keeps the
   `CF_Authorization` cookie and sends it with the token on every request. When Access expires
   the session, the app asks you to sign in again.

The bearer token is still checked behind Access.

## Same Wi-Fi only

For a quick test on your home network, set `CAR_CODE_HOST=0.0.0.0` and use
`http://<computer-ip>:8765` in the app. The app allows cleartext HTTP for this case. Don't
expose port 8765 to the internet this way.
