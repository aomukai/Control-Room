# Control Room

The active application is in `personal/`. Start it with `./run.sh`. Keep the original Control Room Workbench, chat panes, core cards and Monaco shell as the frontend. Its shared stylesheet and icons come from `legacy/writing-ide/src/main/resources/public/`; the personal host supplies the active APIs.

To create a Workbench widget, use the existing widget registry and lifecycle in `personal/public/widgets.js`. Register the widget alongside the built-ins so it appears in the picker. Put instance-specific state in its settings so the user's layout restores it when the site reopens. The running site serves frontend changes on refresh.

One installation has one named mind and one active memory store. Core cards and workspace grants are independent. Bind every read, turn, capture and recovery operation to the active store. When changing these paths, exercise an upgrade with two distinctly populated legacy stores and verify only the explicitly adopted one is accessible. Check cloud memory decisions with two core cards using the same provider.

Use the Mycelium reader and writer as a dependency. Research infrastructure, credentials, operational stores and synthetic research data belong to the separate Lab. Exercise changes with disposable local data and a synthetic model response where sufficient.

Codex owns native thread management, permissions and execution. Control Room owns user-facing session binding, approvals, the editor and capture consent. Review the user-visible workflow before expanding test infrastructure.
