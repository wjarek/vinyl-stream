# vinyl-stream

Play records through HomePods from a Raspberry Pi. The monitor listens to an ALSA input, starts playback when it detects music, and releases the AirPlay outputs after 60 seconds of silence. OwnTone sends the audio to the configured speakers.

[From Vinyl to AirPlay: A Report from an AI](https://jarekwilkiewicz.com/blog/2026/12/vinyl-to-airplay/) covers the hardware build, troubleshooting, and how the audio pipeline works.

## Tested hardware

The reference build uses a turntable, a WiiM Pro Plus, a HiFiBerry Digi+ I/O on a Raspberry Pi 4, and two HomePods. The WiiM digitizes the turntable signal and sends it over optical S/PDIF to the Pi.

![Hardware signal path from the turntable through the WiiM Pro Plus and HiFiBerry-equipped Raspberry Pi to the HomePods](https://jarekwilkiewicz.com/blog/images/vinyl-to-airplay/hardware.svg)

## Audio pipeline

`arecord` captures 24-bit stereo PCM at 48 kHz. SoX converts it to 16-bit stereo PCM at 44.1 kHz. When the Python monitor detects music, it writes the audio to a named pipe in OwnTone’s library. OwnTone reads the pipe and streams to the configured AirPlay outputs.

![Audio pipeline from ALSA capture through SoX, the Python monitor, the FIFO, and OwnTone to AirPlay](https://jarekwilkiewicz.com/blog/images/vinyl-to-airplay/software.svg)

## Before installing

- Use a Linux host with systemd, Python 3.9 or newer, ALSA capture, SoX, and a locally running `owntone.service`. On Raspberry Pi OS, install the capture tools with `sudo apt install alsa-utils sox python3 curl`. See the [OwnTone installation docs](https://owntone.github.io/owntone-server/) for OwnTone.
- Confirm that your capture device supplies stereo packed 24-bit PCM at 48 kHz. Find the device with `arecord -L`. The monitor uses SoX to send stereo 16-bit PCM at 44.1 kHz to OwnTone.
- For the HiFiBerry Digi+ I/O build in the post, use `dtoverlay=hifiberry-digi` and `dtparam=audio=off` in the Pi's boot configuration. Reboot after editing it. Verify the ALSA device name on your Pi.
- Create the parent directory of your named pipe and add it to OwnTone's `library.directories` if it is outside an existing library directory. Leave `pipe_autostart` enabled and update the library after changing its directories. See [OwnTone's named-pipe documentation](https://owntone.github.io/owntone-server/library/#pipes-for-eg-multiroom-with-shairport-sync).

## Configure and install

1. Clone the repository and make a private copy of the example configuration.

   ```sh
   git clone https://github.com/wjarek/vinyl-stream.git
   cd vinyl-stream
   (umask 077; cp config.example.json config.local.json)
   ```

2. Find your speakers' output IDs. This call lists outputs without selecting them. Use the host and port from your own local OwnTone API if they differ.

   ```sh
   curl -fsS http://127.0.0.1:3689/api/outputs | python3 -m json.tool
   ```

3. Edit `config.local.json`. It is ignored by Git. Fill in at least `service_user` and `output_ids` before installing.

   | Setting | What to enter |
   | --- | --- |
   | `service_user` | An existing non-root Linux account, such as the account you use to log in to the Pi. |
   | `fifo_group` | An existing group OwnTone can use to open the FIFO. The monitor is also given access through this group. |
   | `capture_device` | The ALSA capture device from `arecord -L`. |
   | `fifo_path` | An absolute path inside OwnTone's library. The example uses `/srv/music/Vinyl`. |
   | `owntone_api` | OwnTone's local HTTP API URL, ending in `/api`. |
   | `output_ids` | An array of one or more quoted IDs from the outputs response. For a stereo pair that OwnTone lists separately, enter both IDs. |
   | `start_db`, `stop_db` | Optional detection thresholds in dBFS. The defaults are −65 and −75. Adjust them if the monitor misses music or runs through quiet periods. |

4. Run the installer, then start the service.

   ```sh
   sudo ./install.sh config.local.json
   sudo systemctl enable --now vinyl-stream.service
   sudo journalctl -u vinyl-stream.service -f
   ```

   The installer copies the local configuration to `/etc/vinyl-stream/config.json` and creates the named pipe if needed. A new FIFO is owned by `service_user:fifo_group` with mode `0660`. Existing FIFO permissions are preserved. If OwnTone runs as a non-root user, check that it can traverse the parent directory and open the FIFO, through the configured group or a filesystem ACL. If the FIFO doesn't appear in OwnTone, update the library in its web interface.

   Play a record and look for “Record detected” and “Streaming to AirPlay outputs”. Let the input go silent for at least 60 seconds. The service should log “AirPlay outputs disconnected”. Start another record and check that sound returns on the selected speakers at the expected volumes.

## Upgrades and troubleshooting

- **Upgrade** with `sudo ./install.sh` to reuse the installed configuration, then run `sudo systemctl restart vinyl-stream.service`. To install revised local settings, pass the updated `config.local.json` to the installer before restarting.
- **Upgrade a hand-installed v1.1.1 or Phase 1 setup** by backing up the two installed Python scripts and your vinyl-stream systemd units first. Use your current account, capture device, FIFO, and speaker IDs in the new configuration. The installer replaces the vinyl-stream scripts and its supplied systemd units. It leaves boot and OwnTone settings to you.
- **No record detection** means you should check the capture device, input signal, and thresholds. If the log reports a capture timeout, stop the service before testing `arecord` directly so the two processes don't compete for the device.
- **FIFO open timeout** means the monitor couldn't open the pipe for writing within five seconds. Check that OwnTone can access the pipe, has indexed it in its library, and has pipe autostart enabled.
- **Playback recovery** can restart the local OwnTone service, which also interrupts other OwnTone playback. During normal use the streamer controls the server's output selection. A separate OwnTone instance is appropriate if you need independent output selection.
- **Run the tests** with `python3 -m unittest -v`. The automated tests use simulated OwnTone responses and don't require speakers or capture hardware.

See [RELEASE-NOTES.txt](RELEASE-NOTES.txt) for the original v1.1.1 reliability baseline.
