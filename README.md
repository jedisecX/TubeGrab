# TubeGrab

Search, browse by tag and download from several adult video sites in one terminal menu. Built for Termux on Android; also runs on Linux and macOS.

**18+ only.** You must be of legal age where you live.

Supported sites: Pornhub, RedTube, YouPorn, XVideos, XNXX.

## Features

- Searches every enabled site at once and mixes the results
- Merges the sites' tags and categories into one list you can filter and favorite
- Multi-threaded downloads with a progress bar for each video
- One speed cap shared by all downloads, plus spaced-out page requests
- Rotating browser header profiles
- Saved queue: pause with Ctrl+C and resume later
- Library grouped by tag

## Install

### Termux

```bash
pkg update && pkg install python ffmpeg git
pip install -U yt-dlp requests beautifulsoup4 rich
termux-setup-storage
git clone https://github.com/jedisecX/TubeGrab
cd TubeGrab
```

`termux-setup-storage` lets TubeGrab save to your phone's Downloads folder.

### Linux and macOS

Install Python 3.9 or newer and ffmpeg, then:

```bash
git clone https://github.com/jedisecX/TubeGrab
cd TubeGrab
python3 -m venv .venv && source .venv/bin/activate
pip install -U yt-dlp requests beautifulsoup4 rich
```

## Use

```bash
python tubegrab.py            # open the menu
python tubegrab.py URL ...    # download links right away
python tubegrab.py --check    # test search, tags and formats on each enabled site
```

Run `--check` first. It shows which sites work from your connection.

### Results

| Type | To |
|---|---|
| `1,3-5` | queue those videos |
| `a` | queue the whole page |
| `t2` | show the tags on video 2 and open one |
| `n` / `p` | go to the next or previous page |
| `l` | show the list again |
| `d` | download the queue |
| `b` | go back |

### Tags

| Type | To |
|---|---|
| a number | open that tag |
| a word | filter the list |
| `f3` | add or remove tag 3 as a favorite |
| `n` / `p` | go to the next or previous page |
| `x` | clear the filter |
| `r` | reload tags from the sites |
| `b` | go back |

## Settings

Change these from the menu.

| Setting | Default |
|---|---|
| Downloads at once | 3 (up to 8) |
| Total speed cap | 2048 KB/s (0 turns it off) |
| Seconds between page requests | 1.5 |
| Max quality | 720p |
| Hide videos shorter than | 0 minutes |
| Folders | `tag` (or `site`, `site_tag`, `flat`) |
| Hide from phone gallery | yes |
| Download folder | `Downloads/TubeGrab` on Termux, `~/TubeGrab` elsewhere |

Settings, the queue and the library are stored in `~/.config/tubegrab`. Set `TUBEGRAB_HOME` to use another folder.

## Troubleshooting

- **Downloads start failing:** sites change often. Run `pip install -U yt-dlp`.
- **`--check` shows FAIL for search or tags:** the site may have changed its pages. Open an issue with the output.
- **Age-verification or region wall:** TubeGrab reports it and does not bypass it.
- **Can't write to the download folder:** run `termux-setup-storage`, or choose another folder in Settings.

## Responsible use

Download only what you have the right to save, and follow each site's terms and your local law. TubeGrab is not affiliated with any of these sites.

## License

[MIT](LICENSE)
