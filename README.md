# FileKeeper

FileKeeper is an app for Windows 11, macOS and Linux. It runs in the background and does three jobs:

1. **Safely files your email attachments.** It checks your mailboxes and saves every real, *safe*
   attachment (PDFs, documents, photos, spreadsheets…) into folders such as `Receipts/Amazon/2026/`
   or `School/2026/`, skipping logos, signatures and calendar invites. Every file is checked first:
   programs, scripts and disguised files are never saved, and suspicious ones are held in a
   quarantine folder (see [Safety](#safety)). It can also save whole emails, such as receipts
   that have no attachment.
2. **Uploads what it saves to as many places as you like.** Google Drive, OneDrive, Dropbox, MediaFire,
   Box, pCloud, MEGA, Nextcloud/WebDAV, SFTP, Backblaze B2, S3, or any folder or drive. See
   [Uploads](#uploads-to-google-drive-onedrive-mediafire-and-more).
3. **Backs up OneDrive to external drives.** It keeps a full copy of your OneDrive (or Google
   Drive or Dropbox) on one or more external drives. It updates the copy whenever a drive is
   plugged in and the backup is due.

It works with **any** account: Gmail, iCloud, Outlook/Hotmail/Microsoft 365, Yahoo, AOL,
Fastmail or any IMAP server, and any personal, family, work or school OneDrive. It can also read
mail that's already on your computer: the **Apple Mail app** (every account in it), **Thunderbird**,
or any folder of `.eml` / `.emlx` / `.mbox` files. It doesn't depend on Claude connectors, and
anyone can install it on their own computer.

**It only reads your mail.** It never marks messages as read, moves them or deletes them.
**Backups are read-only too:** it connects to OneDrive with read-only permission, so it can't
change your cloud files.

---

## Install

### Download the app (easiest)

Get the file for your computer from the project's **Releases** page. Nothing else needs installing:
Python and the cloud-backup tool (rclone) are inside the app.

| Your computer | Download | Then |
|---|---|---|
| **Windows 11 / 10**, Intel or AMD | `FileKeeper-…-windows-x64-setup.exe` | Run it. It installs for your user only, with no administrator prompt. |
| **Windows 11 on ARM** (Copilot+ PCs, Surface Pro X…) | `FileKeeper-…-windows-arm64-setup.exe` | Same. (The x64 one also works there, through Windows' built-in emulation.) |
| **Mac with Apple silicon** (M1 and later) | `FileKeeper-…-macos-arm64.dmg` | Open it and drag FileKeeper to Applications. |
| **Mac with an Intel chip** | `FileKeeper-…-macos-x64.dmg` | Same. |
| **Linux**, x64 or ARM64 | `FileKeeper-…-linux-x64.tar.gz` / `…-linux-arm64.tar.gz` | Unpack it and run `./install.sh`. |
| Windows without installing | `…-windows-…-portable.zip` | Unzip anywhere and run `FileKeeper.exe`. |

Then open **FileKeeper**. A window walks you through choosing a folder and adding your email
accounts, then shows what it saved and what it blocked. The same program also works as the
command-line tool described below (`FileKeeper.exe run mail`, `filekeeper status`…).

**The first launch shows a security warning.** These builds aren't signed with a paid developer
certificate, so the system doesn't recognise the publisher:

* **Windows:** SmartScreen says "Windows protected your PC". Choose **More info → Run anyway**.
* **Mac:** right-click (or Control-click) FileKeeper in Applications, choose **Open**, then **Open** again.
  If macOS still refuses, go to System Settings → Privacy & Security and choose **Open Anyway**.
* You can check a download against `SHA256SUMS.txt` on the Releases page.

### Install from source (macOS or Linux)

You need Python 3.11 or newer. The installer helps if Python is missing.

```bash
cd filekeeper
./install.sh
```

The installer creates a private environment in `~/.local/share/filekeeper` and adds a
`filekeeper` command in `~/.local/bin`. Then it starts **guided setup**, which walks you through:

| Step | What happens |
|---|---|
| 1. Attachment folder | Pick where files go (default `~/Documents/Email Attachments`) and how far back the first scan reaches (default 365 days). |
| 2. Email accounts | Add as many as you like. FileKeeper tests each login before saving it. Passwords go into the macOS Keychain. |
| 3. AI sorting *(optional)* | Paste an Anthropic API key, and Claude sorts files that none of your rules match. |
| 4. Cloud backup | Sign in to OneDrive in your browser, pick an external drive, and choose how often to back up. |
| 5. Schedule | Turn on background runs: mail every 30 minutes, backups hourly or when a drive is plugged in. |

(The app window does the same steps; this guided setup is the terminal version.)
You can run `filekeeper setup` again any time to add more accounts. Upgrading is the same
process: download the new version, then run `./install.sh` again. Your settings are kept, and
upgraded installs get the safety checks automatically (they're on unless you turn them off).

### Account-specific notes

| Provider | What you need |
|---|---|
| **Gmail / Google Workspace** | An **app password**, not your normal password. Turn on 2-Step Verification, then create one at <https://myaccount.google.com/apppasswords>. FileKeeper scans *All Mail*, which includes archived mail and skips Spam and Trash. Some Workspace admins block app passwords; ask yours to allow them. |
| **iCloud** | An app-specific password from <https://account.apple.com> → Sign-In and Security. |
| **Yahoo / AOL / Fastmail** | An app password from the account's security page (setup shows the link). |
| **Outlook.com / Hotmail / Microsoft 365** | Microsoft doesn't allow passwords for this kind of access, so FileKeeper signs in with a code instead. That needs a free one-time "app registration" (below). |
| **Apple Mail app** | Nothing to sign in to: FileKeeper reads the mail Mail has already downloaded, for every account in it (iCloud, Gmail, Exchange…). Set Mail → Settings → Accounts → *Download Attachments* to **All**, and give Python Full Disk Access (below), because macOS protects `~/Library/Mail`. |
| **Thunderbird / exported mail** | Choose "A folder of mail files" and point it at the folder (Thunderbird: *Help → Troubleshooting Information → Profile Folder*, then `ImapMail` or `Mail`). Reads `.eml`, `.emlx` and mbox files, skipping Junk, Trash, Drafts and Sent. |
| **Anything else** | Choose "Other", then enter the IMAP server, port and password. |

#### Outlook accounts: one-time app registration

1. Sign in at <https://entra.microsoft.com> with any Microsoft account, then open
   **App registrations → New registration**.
2. Name it `FileKeeper`. Under *Supported account types*, choose **Accounts in any organizational
   directory and personal Microsoft accounts**.
3. Under *Redirect URI*, choose **Public client/native (mobile & desktop)** and enter
   `https://login.microsoftonline.com/common/oauth2/nativeclient`.
4. Go to **Authentication → Advanced settings**, set **Allow public client flows** to **Yes**, then save.
5. Go to **API permissions → Add a permission → Microsoft Graph → Delegated → Mail.Read**.
6. Copy the **Application (client) ID** from *Overview* and paste it into setup. Setup shows a
   short code; enter it at <https://microsoft.com/devicelogin>.

You can reuse one registration for every Outlook account and every person you set up.
*(OneDrive backups don't need any of this. They use rclone's built-in sign-in.)*

### macOS permissions (important)

macOS doesn't let background programs use your Documents folder or external drives without
permission. Setup offers to open the right page. Here's how to do it yourself:

1. Go to **System Settings → Privacy & Security → Full Disk Access**, then click **+**.
2. If you installed the **app**, add **FileKeeper** from Applications (the window shows this under Overview once background checks are on). From a source install, press **⌘⇧G** and paste the Python path shown by `filekeeper doctor`, for example
   `/Library/Frameworks/Python.framework/Versions/3.14/bin/python3.14`.

`filekeeper doctor --open-settings` opens that page and shows the file in Finder, so you can drag
it into the list. If you skip this step, background runs may save nothing. `filekeeper status`
and the logs report "macOS blocked access" when that happens.

---

## Safety

Every attachment is checked **before** it is sorted or saved. Nothing is opened or run; files are
judged by name, contents and (for archives and Office files) what is inside them.

| Verdict | Examples | What happens |
|---|---|---|
| **Dangerous** | `.exe`, `.js`, `.pkg`, `.dmg`, `.jar`, `.lnk`… ; a program renamed `invoice.pdf`; `invoice.pdf.exe`; hidden right-to-left name tricks; zips that contain programs or try to write outside their folder | **Blocked**: never written to disk. Logged in `FileKeeper safety log.csv`. |
| **Suspicious** | Word/Excel macros (even in a plain `.docx`); documents that load a remote template; PDFs with JavaScript, launch actions or hidden files; HTML attachments; password-protected or unreadable archives; `.rar`/`.7z`; files from a sender that fails SPF/DKIM/DMARC (possible forgery) | **Held** in `_Quarantine/<year>/name.unsafe`. The `.unsafe` ending keeps it from opening by accident; it has no execute permission. |
| **Safe** | Everything else | Sorted and saved as usual. |

Saved copies of whole emails (`save_email` rules) have blocked attachments removed. Blocked and held
files are never sent to the AI sorter. If the safety check itself fails on a file, the file is held.

Settings (`[safety]` in the config):

```toml
[safety]
enabled = true
on_dangerous = "block"          # or "quarantine" to keep a copy for inspection
on_suspicious = "quarantine"    # or "block" / "allow"
trusted_senders = ["irs.gov", "*@myschool.edu"]   # skip the *suspicious* checks (never the dangerous ones)
allow = ["pdf-javascript"]      # accept specific findings, e.g. fillable PDF forms
allow_extensions = [".command"] # exempt a type from the dangerous list
clamav = "auto"                 # also use ClamAV if installed (`brew install clamav`, with clamd running)
```

A sender that fails authentication loses any trust you gave it. Finding codes are listed in the
safety log's `reasons` column and in `filekeeper safety-check`.

Check any file the same way: `filekeeper safety-check some.pdf other.zip` (exit code 1 if anything
isn't safe). To release a held file, add the sender to `trusted_senders` (or the finding to `allow`)
and run `filekeeper run mail --rescan`; it is then saved normally.

**What this is not.** It's a filter for the usual delivery tricks, not an antivirus. A well-made
document exploit with no macros or scripts can pass, and a malicious file that a trusted sender
forwards is trusted. ClamAV (optional) adds known-signature detection. Keep your OS and apps updated.

## How attachments are sorted

Each attachment goes through these checks, in order:

0. **Safety check** (above).
1. **Junk filter.** Images under 15 KB are skipped (logos, icons, tracking pixels), and so are
   images under 150 KB that are embedded in the body (email signatures). Calendar invites,
   signatures (`.p7s`, `.asc`), `winmail.dat` and vCards are also skipped.
2. **Your rules**, from top to bottom. The first rule that matches decides where the file goes.
3. **A folder you already have, named for the sender.** Mail from `chase.com` goes into your
   existing `Chase` folder, mail from Amazon into `Receipts/Amazon`, and so on (see
   [Existing and new folders](#existing-and-new-folders)).
4. **AI sorting**, if you turned it on. Claude picks one of your existing folders or a category
   from your list, and can add a subfolder per company, school or doctor, such as
   `Financial/Chase`. If nothing fits it can start a new folder.
5. **File type**, if nothing else decided: `Documents`, `Images`, `Spreadsheets`,
   `Presentations`, `Audio`, `Video`, `Archives` or `Other`.

Files are saved as `<category>/<year>/<original name>` by default. If two different files share
a name, the second becomes `name (2).pdf`. A file that arrives a second time, identical, isn't
saved again. Each file's date is set to the email's date. On macOS, Finder's *Get Info → Where
from* shows the sender and subject, so Spotlight can find files by sender.
`FileKeeper index.csv` in the attachment folder lists every saved file and the email it came from.

### Existing and new folders

FileKeeper looks at the folders already inside your attachment folder (two levels deep; year
folders like `2025`, hidden folders and the quarantine are ignored) and uses them:

* **Same folder, however it's spelled.** `receipts`, `Receipts` and `Receipt` all go into the
  `Receipts` you already have, so you never get near-duplicates. `Bank-of-America` and
  `bank of america` are the same folder too.
* **Sender folders.** If a folder is named for who the email is from (`Chase`, `Amazon`,
  `Lincoln High`), that sender's files go there without any rule and without an AI call. If two
  folders both fit equally, FileKeeper doesn't guess and leaves it to the AI or the file type.
* **New folders when nothing fits.** With AI sorting on, Claude may name a new folder
  (`Pets`, `Car/Geico`); otherwise the file-type folders are created as needed. `filekeeper
  folders` lists what FileKeeper can see, and each run reports how many new folders it made
  (a dry run says how many it would make).

Choose how in Settings → Folders, or in the config:

```toml
[sorting]
mode = "existing_and_new"   # default: use my folders, make new ones when nothing fits
# mode = "existing_only"    # never invent folders: use only ones that exist; files that fit nowhere go to "Other"
# mode = "classic"          # ignore what's on disk (the behaviour before this feature)
```

Your own rules always win and use exactly the folder you wrote. When AI sorting is on, your
existing folder **names** (not their contents) are sent to Claude along with the file details
above, so it can choose among them.

### Rules

Edit rules with `filekeeper config edit`. Some examples:

```toml
[[mail.rules]]                       # Amazon: keep receipts *and* the emails themselves
from = ["amazon.com"]                # a domain also matches its subdomains
folder = "Receipts/Amazon"
save_email = true                    # saves the email as a .eml file (opens in Mail)

[[mail.rules]]
subject = "statement|1099|W-2"       # regular expression, case-insensitive
extensions = [".pdf"]
folder = "Financial/{sender_domain}" # placeholders work in folders too

[[mail.rules]]
from = ["*@school.edu", "teacher@gmail.com"]
accounts = ["gmail-me"]              # only for this account
folder = "School"

[[mail.rules]]
filename = ["*.pkpass", "invoice-*.html"]
skip = true
```

Rule conditions are `from`, `subject`, `filename`, `extensions` and `accounts`; every condition
you list must match. Rule actions are `folder`, `skip` and `save_email`.

### AI sorting

**No key? Use your ChatGPT plan through Codex.** Install the [Codex app](https://developers.openai.com/codex),
run `codex login` and choose *Sign in with ChatGPT*, then pick *ChatGPT through Codex* in Settings → AI
sorting (or `provider = "codex"` in `[ai]`; `codex_model` is `gpt-6-luna` by default). Nothing heavy
runs on your computer, and it's usually quicker than a local model. Each email uses a little of your plan's
Codex limit, so a run stops after `plan_calls_per_run` requests (100 by default) and the rest is sorted
next time. FileKeeper removes any API key from Codex's environment, so it can only bill your plan, and
runs it with no shell, no web search and an empty folder, so an email can't make it do anything.

**Or use a free model on your own computer.** Install [Ollama](https://ollama.com), run
`ollama pull gemma3:12b` (about 8 GB; smaller models such as `llama3.1:8b` work too), then choose
*A free model on this computer* in Settings → AI sorting, or `provider = "ollama"` in the `[ai]` table
(`ollama_model`, `ollama_url`). Nothing leaves your computer and it costs nothing. It's somewhat less
sharp than Claude, and slower (a few seconds per email; the first one waits for the model to load,
and a big model next to a game like Minecraft will crawl). Keep Ollama running while FileKeeper checks
mail; if it isn't, FileKeeper says so in the log and files go by your rules and file type instead.
`filekeeper doctor` checks it. The rest of this section describes the Claude option.

Run `filekeeper setup-ai` to turn it on, or turn it on during setup. For each email whose files
no rule matched, FileKeeper sends Claude the **sender, subject, date, file names, types and sizes,
and the first ~600 characters of the email text**. It never sends the files themselves. Set
`send_body_snippet = false` to leave out the text.

To change the folders, edit the `[[ai.categories]]` entries in the config; the name and
description guide the choice. The default model is `claude-opus-5-5`, which costs roughly a cent
per email with attachments. Setting `model = "claude-haiku-5-5"` cuts that to about 1/40th, and
it's usually just as good for this task. If the API key stops working, FileKeeper falls back to
file-type folders and keeps going.

---

## Uploads to Google Drive, OneDrive, MediaFire and more

Open **Uploads → Add destination** in the app (or run `filekeeper add-upload`). Add as many as you
like; every saved file is copied to each one, right after each mail check.

| Service | How you connect |
|---|---|
| **Google Drive**, **OneDrive**, **Dropbox**, **Box**, **pCloud** | A browser window opens and you sign in to the service. For Google Drive, FileKeeper can only see the files it uploads, not the rest of your Drive. |
| **MediaFire** | Your MediaFire email and password, plus the ID of a free "application" you create in MediaFire (below). |
| **MEGA**, **Nextcloud / ownCloud / WebDAV**, **SFTP**, **Backblaze B2**, **S3 and compatible** | The account details the service gives you (use an app password or a limited key where it offers one). |
| **A folder or drive on this computer** | Pick any folder: an external drive, a network share, or a folder that the iCloud Drive / OneDrive / Google Drive / Dropbox desktop app already syncs. |
| **Anything else** | `filekeeper add-upload`, last choice: opens rclone's own menu, which knows more than 70 services. |

How it behaves:

* **Each file is sent once.** FileKeeper remembers what it has sent to each place. A file you later delete
  from the cloud is not sent again, and big archives aren't re-listed every time.
* **Nothing is ever deleted or overwritten at the destination.** (When copying to a folder, a clash gets a
  numbered name.)
* **Held and blocked files never leave your computer.** The `_Quarantine` folder, `*.unsafe` files and the
  safety log are always left out, whatever else you set.
* **Choose what to send.** Untick "Also upload the files I've already saved" to send only new files from now on.
  Add `exclude = ["*.tmp", "/Private/**"]` to a destination in the settings file to leave more out.
* If one destination fails (expired sign-in, drive unplugged, full), the others still run. Use **Sign in
  again** (or `filekeeper reconnect NAME`) to fix an expired one.
* Files are sent after every mail check, or on demand with **Upload now** / `filekeeper run upload`.

**MediaFire setup.** MediaFire needs to know which program is uploading. Sign in at mediafire.com →
Account Settings → **Developers**, create an application, and copy its **Application ID** (and **API
key**, if it shows one) into FileKeeper. Your password is sent only to mediafire.com. If you normally
sign in to MediaFire with Google or Facebook, set a MediaFire password first. MediaFire isn't supported
by rclone, so FileKeeper talks to MediaFire's own API directly. That code is written from MediaFire's
published documentation and tested against a stand-in server, **not yet against a real MediaFire
account**: if sign-in or an upload fails, the message from MediaFire is shown and the logs have details.

**Privacy.** Passwords and keys are kept in your computer's keychain (MediaFire) or in FileKeeper's private
`rclone.conf` (everything else, stored in rclone's protected form and readable only by you). The Google /
Microsoft / Dropbox sign-ins give FileKeeper a revocable token, not your password.

## OneDrive backups

Each backup creates this layout on the drive:

```
<your folder>/OneDrive/
├── Current/                 a full, browsable copy of your OneDrive
└── Versions/
    └── 2026-10-09_030012/   files deleted or changed in the cloud since the previous backup
```

* **Mirror mode** (the default) keeps `Current` identical to OneDrive. Anything the cloud
  deletes or overwrites isn't lost; it moves into a dated `Versions` folder, which is deleted
  after `keep_versions_days` (default 90). **Copy mode** never removes anything from the backup.
* If the drive isn't plugged in, the backup waits and runs soon after you connect it. FileKeeper
  never writes to a missing drive, so it can't fill your internal disk by mistake.
* You can back up to several drives at once. The first backup can take hours; later runs only
  copy what changed.
* *Personal Vault* can't be read by any outside app, so it's left out. OneNote notebooks are left
  out because rclone can't download them as files; export them from OneNote if you need copies.
* Microsoft expires the sign-in after 90 days without use. Run `filekeeper reconnect OneDrive`
  if `status` says so.

The transfers run on [rclone](https://rclone.org), a free and widely used sync tool. Setup
installs it with Homebrew if it's missing. The same setup also handles Google Drive and Dropbox.

---

## Everyday commands

```
filekeeper status                     what happened recently, and any problems
filekeeper run mail --dry-run --limit 20   preview where files would go (saves nothing)
filekeeper run all                    run everything now
filekeeper run backup                 back up now (shows progress)
filekeeper run upload                 send newly saved files to every upload destination now
filekeeper add-upload                 link Google Drive, OneDrive, Dropbox, MediaFire, a folder…
filekeeper gui                        open the app window (what double-clicking the app does)
filekeeper doctor                     test every login, folder and drive
filekeeper safety-check FILE...       check any file the way incoming attachments are checked
filekeeper reconnect NAME             new password or sign-in for an account or backup
filekeeper add-account | add-backup | setup-ai
filekeeper config edit                open the settings file (validated when you close it)
filekeeper logs                       recent log lines
filekeeper schedule install | remove | status
filekeeper run mail --rescan          scan lookback_days again (already-saved files are not duplicated)
```

## Configuration reference

The settings file is `~/.config/filekeeper/config.toml` (Windows: `%APPDATA%\FileKeeper\config.toml`). Setup writes it with a comment on every
setting.

| Setting | Default | Meaning |
|---|---|---|
| `mail.root` | `~/Documents/Email Attachments` | Where files are saved |
| `mail.path_template` | `{category}/{year}/{filename}` | Layout under root. Placeholders: `{category} {year} {month} {day} {date} {account} {sender_name} {sender_email} {sender_domain} {subject} {filename} {stem} {ext}` |
| `mail.email_filename` | `{date} {subject}.eml` | Name used when `save_email` keeps a whole message |
| `mail.interval_minutes` | 30 | How often the background job checks mail |
| `mail.lookback_days` | 365 | How far back the first scan reaches (0 = all mail) |
| `mail.max_download_mb_per_run` | 1500 | Spreads big first scans over several runs (Gmail allows about 2.5 GB/day over IMAP) |
| `mail.min_image_kb` / `min_inline_image_kb` | 15 / 150 | Junk-image thresholds |
| `mail.ignore_extensions` / `ignore_filenames` | invites, signatures, `winmail.dat` | Never saved |
| `mail.dedupe` | true | Identical files are saved once |
| `[[mail.accounts]] folders` | Gmail `["@all"]`, others `["INBOX", "@archive"]` | Folders to scan. `@all`, `@archive` and `@sent` find the right folder on any server, in any language |
| `[[mail.accounts]] provider` | `imap` | `imap`, `outlook`, `applemail` (the Mail app) or `folder` (Thunderbird / exported files) |
| `[[mail.accounts]] path` / `account_id` | | applemail: Mail's data folder (auto-detected) and one account's folder; folder: the folder to read |
| `[[mail.accounts]] folders` / `exclude_folders` | | applemail/folder: only these mailbox names / never these (Junk, Trash, Drafts, Sent are skipped by default) |
| `safety.*` | see [Safety](#safety) | Attachment safety checks |
| `ai.model` / `ai.effort` | `claude-opus-5-5` / `low` | Model used for sorting |
| `[[upload]] kind` / `provider` / `service` | | `rclone`, `folder` or `mediafire`; which service it is; its display name |
| `[[upload]] remote` / `path` | | rclone: the remote's name (`fk-…`) and the folder inside it. folder: the full folder path |
| `[[upload]] email` / `app_id` | | MediaFire only (the password and API key are in the keychain) |
| `[[upload]] only_new_since` | 0 | Unix time; only files saved after it are sent (0 = everything) |
| `[[upload]] exclude` | `[]` | Extra patterns to leave out (quarantine and the safety log are always left out) |
| `[[upload]] enabled` | true | Pause a destination |
| `[[backup]] destinations` | | One or more folders on external drives |
| `[[backup]] mode` | `mirror` | `mirror` or `copy` |
| `[[backup]] interval_hours` | 24 | Minimum time between backups |
| `[[backup]] require_external` | true | Refuse destinations on the internal disk |
| `[[backup]] exclude` | `["/Personal Vault/**"]` | rclone filter patterns |
| `[[backup]] source_path` | `""` | Back up only this folder of the cloud drive |
| `notify_on_error` / `notify_on_success` | true / false | Desktop notifications |

## Where things live

| What | Where |
|---|---|
| Settings | `~/.config/filekeeper/` (`config.toml`, `rclone.conf`) |
| Passwords and API key | macOS Keychain, or Windows Credential Manager (service "filekeeper"); on Linux without a keyring, `~/.config/filekeeper/secrets.json` (owner-only) |
| History (what was scanned and saved) | `~/.local/share/filekeeper/state.db` |
| Blocked / held files | `FileKeeper safety log.csv` in the attachment folder; held files in `_Quarantine/` |
| Logs | `~/Library/Logs/filekeeper/` (macOS), `~/.local/state/filekeeper/logs/` (Linux) or `%LOCALAPPDATA%\FileKeeper\Logs` (Windows) |
| Background jobs | `~/Library/LaunchAgents/com.filekeeper.*.plist` (macOS), `~/.config/systemd/user/filekeeper-*` (Linux) or Task Scheduler → `FileKeeper\mail` and `FileKeeper\backup` (Windows) |

## Troubleshooting

* **"rejected the login".** Gmail, iCloud and Yahoo need an *app password*. Run `filekeeper
  reconnect NAME` to enter a new one.
* **Files don't appear when the job runs in the background, but `filekeeper run mail` works.**
  This is the macOS permission problem. See [macOS permissions](#macos-permissions-important).
* **"drive … is not connected".** Expected while the drive is unplugged. The backup runs after you
  plug it in.
* **"is on the same disk as your home folder".** The destination isn't an external drive. Choose
  a folder on the drive, or set `require_external = false` if that's what you want.
* **The first scan stopped early.** That's the download limit. It continues on the next run.
* **A file you expected is in `_Quarantine`, or missing.** Check `FileKeeper safety log.csv` for the
  reason. If you trust the sender, add them to `trusted_senders` and run `filekeeper run mail --rescan`.
* **Apple Mail: "macOS blocked access".** Give Full Disk Access to the Python shown by
  `filekeeper doctor` (and to Terminal while running setup by hand).
* **Apple Mail finds fewer attachments than expected.** Mail only keeps what it has downloaded; set
  *Download Attachments* to **All** in the account's settings.
* **Windows: files aren't saved into Documents or Desktop.** Windows "Controlled folder access" may be
  blocking FileKeeper. In Windows Security → Virus & threat protection → Ransomware protection, allow
  FileKeeper through, or pick a different folder.
* **The app window doesn't open.** It uses Edge, Chrome, Brave or Chromium as an app-style window and
  falls back to your normal browser. `filekeeper gui --no-window` prints the address to open yourself.
* **An upload says the sign-in was rejected or expired.** Use **Uploads → Sign in again** or
  `filekeeper reconnect NAME`. Nothing already uploaded is lost, and unsent files go next time.
* **An upload destination says "isn't connected".** It's a folder on a drive that's unplugged. It resumes by itself.
* **Google Drive shows "Google hasn't verified this app".** The upload engine (rclone) uses its own Google
  sign-in client. Choose Advanced → Continue. FileKeeper can only see files it uploads itself.
* Run `filekeeper doctor` to check everything at once.

## Updates

FileKeeper checks for a newer version about once a day, using this project's GitHub **Releases** page. You
choose what happens (Settings → Updates):

* **Tell me, and I'll choose** (the default): a banner offers **Update now**, **Later** or **Skip this
  version**, and a notification appears once when the window is closed.
* **Update automatically**: background runs download and install it by themselves, only when the window isn't open.
* **Never check.**

You can also press **Check now**, or run `filekeeper update` (`--check` to only look, `-y` to skip the question).
Choose **Also try beta versions** to get early releases.

Downloads come only from GitHub, are checked against the checksums published with the release (a mismatch
installs nothing), and only newer versions are ever offered. The Windows installer and Mac app update
in place; Linux re-runs its `install.sh`. Portable copies and source installs just show the release page.
The apps aren't code-signed, so after an update macOS may ask again for Full Disk Access.

**Publishing an update** (for whoever maintains the project): see [RELEASING.md](RELEASING.md). In short,
`python packaging/release.py 1.4.1`.

## Uninstall

**Windows:** Settings → Apps → FileKeeper → Uninstall (it also removes the background jobs).
**Mac:** run `FileKeeper.app/Contents/MacOS/FileKeeper uninstall`, then drag the app to the Bin.
**Linux (from the app download):** run `./uninstall.sh`.

From a source install:

```bash
./uninstall.sh            # remove the program and background jobs; keep settings
./uninstall.sh --purge    # also delete settings, history, logs and stored passwords
```

Your saved attachments and backups are never deleted.

## Building the apps

The downloads are built by `.github/workflows/build.yml` (GitHub Actions): push a tag such as
`v1.2.0` and it builds every installer and publishes them as a release. To build for your own computer:

```bash
pip install . pyinstaller pillow
python packaging/fetch_rclone.py      # bundles rclone, checked against its published checksums
python packaging/build.py             # → dist/release/
```

Windows installers need [Inno Setup 6](https://jrsoftware.org/isinfo.php); each kind of app can only be
built on its own operating system and CPU type, which is why the workflow uses one runner for each.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/pytest
```

The tests run the mail pipeline against a real in-memory IMAP server (Twisted). They also check
the AI request through the real Anthropic SDK with a mocked network, run backups through a
stand-in `rclone`, run the safety scanner against crafted malicious files (disguised programs,
macro documents, hostile archives), and read synthetic Apple Mail / Thunderbird trees. ClamAV is
tested with a stand-in program. Nothing in the test suite touches your accounts or Keychain.
