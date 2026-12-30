#!/bin/sh
# Compile the shipped GestureController.cs with the simulation tests and run.
# Needs mcs + mono (VM has both). No desktop, no server, no network.
set -eu
cd "$(dirname "$0")"
BODY="../body/Basis Server/BasisNetworkClientConsole/BasisNetworkClientConsole/Avatar/GestureController.cs"
OUT="$(mktemp -d)/gesture-tests.exe"
mcs -out:"$OUT" "$BODY" GestureControllerTests.cs
mono "$OUT"
