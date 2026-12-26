# Gangway AIS feeder

Send the AIS your receiver hears to [Gangway AIS](https://gangwayais.com) under your own station key.
One small program and one command to install it.

It works with AIS-catcher, rtl_ais, a dAISy and any receiver or server that gives out NMEA over UDP, TCP or a serial port. It runs on a Raspberry Pi, on any Linux computer with systemd and in Docker. It needs Python 3.9 or newer and nothing else.

## 1. Get your free station key

Open the feed page on **https://gangwayais.com/stations/feed-us/**, accept the Station Agreement and copy your station key. It starts with `gw`.

The key is required. Without a valid key the feeder sends nothing and stops with a message. Your station also gets its own station page on Gangway AIS.

Your private station page also gives you your own station's data of the last 30 days, raw or decoded, under **Your data**, free for any use, commercial use included. To read it from your own code, press **Make my key** under **Your station API key** on that page, confirm with the code we email you and send the key to `https://gangwayais.com/api/own/v1/raw?from=YYYY-MM-DD&to=YYYY-MM-DD` as `Authorization: Bearer YOUR_KEY`.

## 2. Install

### Raspberry Pi or any Linux computer with systemd

```sh
curl -fsSL https://raw.githubusercontent.com/gangwayais/gangway-feeder/main/install.sh | sudo bash
```

The script asks for your station key, installs the feeder as the service `gangway-feeder` and starts it. The feeder listens on UDP port 10110.

- For a dAISy on USB, end the line with `sudo bash -s -- --serial /dev/ttyACM0` instead.
- To read from a TCP server, end it with `sudo bash -s -- --tcp localhost:10110`.
- Run the same line again at any time to update. Your settings are kept.

### Docker

```sh
git clone https://github.com/gangwayais/gangway-feeder.git
cd gangway-feeder
echo "GANGWAY_KEY=your-station-key" > .env      # put your real key here
docker compose up -d --build
```

### By hand, with your own systemd service

```sh
sudo mkdir -p /opt/gangway-feeder
sudo curl -fsSL -o /opt/gangway-feeder/gangway_feeder.py \
  https://raw.githubusercontent.com/gangwayais/gangway-feeder/main/gangway_feeder.py
echo "GANGWAY_KEY=your-station-key" | sudo tee /etc/gangway-feeder.conf >/dev/null
sudo chmod 600 /etc/gangway-feeder.conf
```

`/etc/systemd/system/gangway-feeder.service`:

```ini
[Unit]
Description=Gangway AIS feeder
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 /opt/gangway-feeder/gangway_feeder.py
Restart=always
RestartSec=10
RestartPreventExitStatus=2

[Install]
WantedBy=multi-user.target
```

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now gangway-feeder
```

The install script does the same and also runs the feeder as its own user with no login.

## 3. Point your receiver at it

| Receiver | What to add |
|---|---|
| AIS-catcher | `-u localhost 10110` (in Docker Compose: `-u gangway-feeder 10110`) |
| rtl_ais | sends to port 10110 by default. To be explicit: `-h localhost -P 10110` |
| dAISy (USB) | install with `--serial /dev/ttyACM0` (Docker: `GANGWAY_SERIAL` and `devices`) |
| Signal K, kplex, OpenCPN or AIS-catcher as a TCP server | install with `--tcp localhost:10110` (use the server's own port) |

Then watch the feeder:

```sh
journalctl -u gangway-feeder -f        # Raspberry Pi or Linux
docker logs -f gangway-feeder          # Docker
```

The line `first batch accepted for station ...` means Gangway AIS receives your station. Your station page on Gangway AIS then fills.

## What it sends

- Only the raw AIS NMEA sentences your receiver hears (`!AIVDM`), exactly as received. Other lines, such as GPS positions, are dropped on your computer.
- Your own vessel (`!AIVDO`) stays on board unless you set `GANGWAY_SEND_OWN=true`.
- Sentences go every 30 seconds, compressed, over HTTPS to the host name `ais.gangway.app`, with your station key in the request header.
- If the connection drops, the feeder keeps at most the last two minutes and lets older sentences go. Late data never shows as live.
- Nothing else. No files, no system details and no data from other programs.

## Stop or remove

| | Raspberry Pi or Linux | Docker |
|---|---|---|
| Stop | `sudo systemctl stop gangway-feeder` | `docker compose stop` |
| Start again | `sudo systemctl start gangway-feeder` | `docker compose start` |
| Status | `systemctl status gangway-feeder` | `docker compose ps` |
| Remove | `curl -fsSL https://raw.githubusercontent.com/gangwayais/gangway-feeder/main/install.sh \| sudo bash -s -- --uninstall` | `docker compose down` |

Removing deletes the program, the settings with your key, the service and its user.

## Settings

The install script keeps settings in `/etc/gangway-feeder.conf` (readable by root only). In Docker they are environment variables with the same names.

| Setting | What it does | Default |
|---|---|---|
| `GANGWAY_KEY` | Your station key. Required. | none |
| `GANGWAY_UDP_LISTEN` | UDP port, or `host:port`, to listen on. `off` turns UDP off. | `10110` |
| `GANGWAY_TCP` | `host:port` of an NMEA TCP server to read from. Separate several with commas. | none |
| `GANGWAY_SERIAL` | Serial device of a receiver, for example `/dev/ttyACM0`. | none |
| `GANGWAY_BAUD` | Serial speed. | `38400` |
| `GANGWAY_SEND_OWN` | `true` also sends your own vessel (VDO). | `false` |
| `GANGWAY_INTERVAL` | Seconds between sends, 5 to 120. | `30` |

After changing the file: `sudo systemctl restart gangway-feeder`.

Install script options: `--key`, `--udp PORT`, `--tcp HOST:PORT`, `--serial DEVICE`, `--baud N`, `--send-own`, `--status`, `--uninstall`. When piping from curl, put them after `bash -s --`.

## Check your receiver first

To see whether AIS reaches the feeder without sending anything:

```sh
sudo systemctl stop gangway-feeder
python3 /opt/gangway-feeder/gangway_feeder.py --check
sudo systemctl start gangway-feeder
```

It listens for 20 seconds and counts the AIS sentences that arrive.

## Troubleshooting

| You see | What to do |
|---|---|
| `No station key` | Get your key on https://gangwayais.com/stations/feed-us/ and set `GANGWAY_KEY` (or run the install script again). |
| `not a valid key` | A key is `gw` followed by 32 characters 0-9 and a-f. Copy it again from the feed page. |
| `did not accept the station key` | The key is not known. Check it on the feed page. The feeder keeps running and tries again every 5 minutes. |
| `no AIS sentences received` | Your receiver is not sending to the feeder. Check the line from step 3 and run `--check`. |
| `could not deliver` | The internet connection or Gangway AIS is not reachable. The feeder tries again by itself. |
| `cannot open UDP 10110` | Another program already listens on that port. Pick another with `--udp 10111` and point the receiver there. |
| Serial: `permission denied` | Run the install script with `--serial`. It gives the service access to that device. |
| Docker shows `unhealthy` | No batch was accepted in the last 10 minutes. Look at `docker logs gangway-feeder`. |

## Signal K

For boats running Signal K there is a plugin in [`signalk-gangway-ais/`](signalk-gangway-ais/). It sends the same AIS sentences under your station key. Install it from this repository for now. The npm package comes later.

## Tests

```sh
bash tests/run.sh                         # feeder
cd signalk-gangway-ais && npm test        # Signal K plugin
```

The tests talk only to a stand-in intake on your own computer.

## Licence

MIT. Copyright (c) 2026 Gangway AIS. See [LICENSE](LICENSE).

AIS data can be missing, delayed or wrong. Not for navigation.
