#!/bin/bash
# Install "Send to EO1" macOS Finder Quick Action (right-click photos/videos in Finder -> Quick Actions -> Send to EO1)
# and install the `eo1-send` CLI into ~/.local/bin/eo1-send.
#
# Usage:
#   bash tools/install-mac-quick-action.sh [eo1.local:2324] [token]
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
HOST="${1:-${EO1_HOST:-eo1.local:2324}}"
TOKEN="${2:-${EO1_TOKEN:-eo1}}"

mkdir -p "$HOME/.local/bin"
cp -f "$HERE/eo1-send" "$HOME/.local/bin/eo1-send"
chmod +x "$HOME/.local/bin/eo1-send"

WF="$HOME/Library/Services/Send to EO1.workflow/Contents"
mkdir -p "$WF"

cat > "$WF/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>NSServices</key>
	<array>
		<dict>
			<key>NSMenuItem</key>
			<dict>
				<key>default</key>
				<string>Send to EO1</string>
			</dict>
			<key>NSMessage</key>
			<string>runWorkflowAsService</string>
			<key>NSSendFileTypes</key>
			<array>
				<string>public.image</string>
				<string>public.movie</string>
			</array>
		</dict>
	</array>
</dict>
</plist>
PLIST

# Escape XML special chars in host/token
esc_xml() { printf '%s' "$1" | sed 's/&/\&amp;/g; s/</\&lt;/g; s/>/\&gt;/g'; }
HOST_XML="$(esc_xml "$HOST")"
TOKEN_XML="$(esc_xml "$TOKEN")"

cat > "$WF/document.wflow" <<WFLOW
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>AMApplicationBuild</key>
	<string>523</string>
	<key>AMApplicationVersion</key>
	<string>2.10</string>
	<key>AMDocumentVersion</key>
	<string>2</string>
	<key>actions</key>
	<array>
		<dict>
			<key>action</key>
			<dict>
				<key>AMAccepts</key>
				<dict>
					<key>Container</key>
					<string>List</string>
					<key>Optional</key>
					<true/>
					<key>Types</key>
					<array>
						<string>com.apple.cocoa.path</string>
					</array>
				</dict>
				<key>AMActionVersion</key>
				<string>2.0.3</string>
				<key>AMApplication</key>
				<array>
					<string>Automator</string>
				</array>
				<key>AMParameterProperties</key>
				<dict>
					<key>COMMAND_STRING</key>
					<dict/>
					<key>CheckedForUserDefaultShell</key>
					<dict/>
					<key>inputMethod</key>
					<dict/>
					<key>shell</key>
					<dict/>
					<key>source</key>
					<dict/>
				</dict>
				<key>AMProvides</key>
				<dict>
					<key>Container</key>
					<string>List</string>
					<key>Types</key>
					<array>
						<string>com.apple.cocoa.path</string>
					</array>
				</dict>
				<key>ActionBundlePath</key>
				<string>/System/Library/Automator/Run Shell Script.action</string>
				<key>ActionName</key>
				<string>Run Shell Script</string>
				<key>ActionParameters</key>
				<dict>
					<key>COMMAND_STRING</key>
					<string>export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
ALBUM=\$(osascript -e 'try
  text returned of (display dialog "Album name (leave blank for Your pictures):" default answer "" with title "Send to EO1")
on error
  "__CANCEL__"
end try' 2&gt;/dev/null || echo "")
[ "\$ALBUM" = "__CANCEL__" ] &amp;&amp; exit 0
ARGS=(--host "${HOST_XML}" --token "${TOKEN_XML}")
[ -n "\$ALBUM" ] &amp;&amp; ARGS+=(--album "\$ALBUM")
if OUT=\$(python3 "$HOME/.local/bin/eo1-send" "\${ARGS[@]}" "\$@" 2&gt;&amp;1); then
  osascript -e "display notification \"Sent \$# item(s) to EO1\" with title \"EO1\""
else
  osascript -e "display alert \"Send to EO1 failed\" message \"\${OUT//\"/\\\"}\""
fi</string>
					<key>CheckedForUserDefaultShell</key>
					<true/>
					<key>inputMethod</key>
					<integer>1</integer>
					<key>shell</key>
					<string>/bin/bash</string>
					<key>source</key>
					<string></string>
				</dict>
				<key>BundleIdentifier</key>
				<string>com.apple.RunShellScript</string>
				<key>CFBundleVersion</key>
				<string>2.0.3</string>
				<key>CanShowSelectedItemsWhenRun</key>
				<false/>
				<key>CanShowWhenRun</key>
				<true/>
				<key>Category</key>
				<array>
					<string>AMCategoryUtilities</string>
				</array>
				<key>Class Name</key>
				<string>RunShellScriptAction</string>
				<key>InputUUID</key>
				<string>EO1-SEND-INPUT-0001</string>
				<key>OutputUUID</key>
				<string>EO1-SEND-OUTPUT-0001</string>
				<key>UUID</key>
				<string>EO1-SEND-ACTION-0001</string>
				<key>UnlocalizedApplications</key>
				<array>
					<string>Automator</string>
				</array>
			</dict>
		</dict>
	</array>
	<key>connectors</key>
	<dict/>
	<key>workflowMetaData</key>
	<dict>
		<key>applicationBundleIDsByPath</key>
		<dict/>
		<key>applicationPaths</key>
		<array/>
		<key>inputTypeIdentifier</key>
		<string>com.apple.Automator.fileSystemObject</string>
		<key>outputTypeIdentifier</key>
		<string>com.apple.Automator.nothing</string>
		<key>presentationMode</key>
		<integer>15</integer>
		<key>processesInput</key>
		<integer>0</integer>
		<key>serviceInputTypeIdentifier</key>
		<string>com.apple.Automator.fileSystemObject</string>
		<key>serviceOutputTypeIdentifier</key>
		<string>com.apple.Automator.nothing</string>
		<key>serviceProcessesInput</key>
		<integer>0</integer>
		<key>workflowTypeIdentifier</key>
		<string>com.apple.Automator.servicesMenu</string>
	</dict>
</dict>
</plist>
WFLOW

echo "Installed:"
echo "  CLI:          $HOME/.local/bin/eo1-send"
echo "  Quick Action: $HOME/Library/Services/Send to EO1.workflow"
echo "Right-click any photo or video in Finder -> Quick Actions -> Send to EO1."
