# Location Studio - FAQ

## Wi-Fi / Tunnel Connection
- Ensure iTunes / Apple Devices is installed on Windows so Bonjour / USB drivers are available.
- Unlock the iPhone and trust this computer if prompted.
- Enable **Developer Mode** under `Settings → Privacy & Security → Developer Mode` on iOS 16+.
- If prompted by Windows Firewall, allow access on both **Public** and **Private** networks.

## iPhone Share Bridge
- Start the bridge on port `54326` and ensure iPhone and PC share the same Wi-Fi network.
- Share any Maps pin to `http://<LAN-IP>:54326/share?dest=SHORTCUT_INPUT&autostart=1`.
