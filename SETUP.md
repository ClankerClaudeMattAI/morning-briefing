# Your setup (once)

1. **GitHub:** create a free account and a **public** repository called `morning-briefing`. Then in Claude, open Settings and connect GitHub, giving it access to that repository.
2. **Pages:** in the repository, Settings > Pages > Source: choose **GitHub Actions**.
3. **Voice key:** go to aistudio.google.com, press **Get API key** and create one without adding billing. In the repository, Settings > Secrets and variables > Actions > **New repository secret**. Name it `GEMINI_API_KEY` and paste the key. Never paste it into a chat.
4. **Pick voices:** once Claude has uploaded the files, open Actions > **0. Voice auditions** > Run workflow. Listen at `https://YOURNAME.github.io/morning-briefing/` and tell Claude which two you want.

# The iPhone Shortcut

Create a shortcut called **Morning Briefing**. `SITE` means `https://YOURNAME.github.io/morning-briefing`.

1. **Get Contents of URL** `SITE/date.txt`
2. **Format Date**: Current Date, custom format `yyyy-MM-dd`
3. **If** the contents (as text) contain the formatted date:
   - **Get Contents of URL** `SITE/latest.mp3`
   - **Set Playback Destination**: your Apple TV (or leave this out to use the phone)
   - **Play Sound**: the file from the step above
   - **Get Contents of URL** `SITE/links.txt` > **Split Text** by new lines > **Repeat with Each** > **Add to Reading List**
4. **Otherwise: Speak Text** "Today's briefing hasn't arrived."
5. **FT Big Read:** **Get Items from RSS Feed** `https://www.ft.com/the-big-read?format=rss`, 1 item > **Show Notification** with its Name > **Add to Reading List**
6. **FT markets:** the same with `https://www.ft.com/markets?format=rss`, 3 items, using **Repeat with Each**

Then Automation > + > **Alarm** > **Is Stopped** > your weekday alarm > **Run Immediately** > Morning Briefing.

Action names can differ slightly between iOS versions. If playback stops the reading list from being added, move the links part above the audio part.
