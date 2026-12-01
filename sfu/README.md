# SFU mode (mediamtx)

```
sender --WHIP (1 copy per camera)--> mediamtx --WHEP (1 copy per viewer)--> browsers
```

## Server
1. Edit `mediamtx.yml`: set `webrtcAdditionalHosts` to the server's public IP/DNS name.
2. `docker compose -f sfu/docker-compose.yml up -d`
3. Open firewall: TCP 8889 (WHIP/WHEP), UDP+TCP 8189 (media).
4. Run the Go signaling/static server as before (it still serves the page and relays timing).

## Sender
```
python3 main.py --codec h264 --topics /camera1/image_raw ... \
    --signaling ws://SERVER:8080 --sfu http://SERVER:8889
```
Without `--sfu` the old peer-to-peer mode is used unchanged.

## Browser
Open the page as usual. It switches to WHEP automatically when the sender
registers in SFU mode. Override the SFU address with `?sfu=http://host:8889`
(default: same host as the page, port 8889).
If the page is served over HTTPS, the SFU must be HTTPS too (mixed content).

## Check it works
- mediamtx log: `is publishing to path 'camera1_image_raw', 1 track (H264)`
- `curl -s http://SERVER:8889/camera1_image_raw/whep -X OPTIONS -i` -> 204
