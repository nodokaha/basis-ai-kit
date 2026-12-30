#!/bin/sh
# Compile the shipped PoseController.cs with the simulation tests and run.
# Needs mcs + mono (VM has both). No desktop, no server, no network.
set -eu
cd "$(dirname "$0")"
BODY="../body/Basis Server/BasisNetworkClientConsole/BasisNetworkClientConsole/Avatar/PoseController.cs"
OUT="$(mktemp -d)/pose-tests.exe"
mcs -langversion:7.2 -out:"$OUT" "$BODY" PoseControllerTests.cs
mono "$OUT"
