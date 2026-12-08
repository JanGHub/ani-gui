# Ani

A modern desktop window for [ani-cli](https://github.com/pystardust/ani-cli): browse trending anime with posters,
search, pick an episode, play it in mpv, and let it remember what you watched and where you stopped.

## Run it (Windows 10/11, nothing else needed)

Open **PowerShell** (a normal window, not "as administrator") and paste:

```powershell
irm https://raw.githubusercontent.com/JanGHub/ani-gui/main/install.ps1 | iex
```

The first run installs what it needs (git, mpv, fzf, ffmpeg, yt-dlp, ani-cli, Python) with
[scoop](https://scoop.sh) into your user folder, so it takes a few minutes and downloads a few hundred MB.
It then starts the app and adds an **Ani** shortcut to your desktop and Start menu. Run the same command again any time to update.

## Use it

- Type a title and press Enter. Results are sorted by popularity; the start page shows what is trending.
- Click a poster, choose an episode, press **Play**. **SUB / DUB** switches the audio.
- **History** lists what you started. An episode counts as watched when you close the player past 80%.
  The next time you open a show, the episode box already holds the one to watch next.
- **Fast start:** while you read a show's page, the app already looks up the stream for the episode in the box (and again when you change it). Play then opens the player almost at once; if you press it sooner, it just waits for that lookup. The next episode is looked up while you watch.
- **Bookmarks:** press the star next to Play to save a show; the **Bookmarks** button in the top bar lists them. Bookmarked posters carry a gold star.
- **Download** saves an episode with ani-cli. **Continue** opens ani-cli's own "continue watching" menu.

Your history and bookmarks are stored next to the app in `%LOCALAPPDATA%\ani-gui` (`ani_gui_history.json`, `ani_gui_bookmarks.json`).
Covers and the last trending list are cached in its `cache` folder, so the app opens fast after the first start.

## Notes

- ani-cli scrapes third-party streaming sites. Check what is legal where you live.
- Play and Download use ani-cli's first search hit for the title, which can occasionally be a different season of the same show.
- To remove it: delete `%LOCALAPPDATA%\ani-gui` and the two shortcuts. `scoop uninstall ani-cli mpv fzf yt-dlp ffmpeg` removes the tools.
