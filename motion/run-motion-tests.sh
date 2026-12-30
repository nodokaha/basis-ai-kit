#!/bin/sh
# Compile the shipped MotionController.cs with the simulation tests and run.
# Needs mcs + mono (VM has both). No desktop, no server, no network.
set -eu
cd "$(dirname "$0")"
BODY="../body/Basis Server/BasisNetworkClientConsole/BasisNetworkClientConsole/Client/MotionController.cs"
OUT="$(mktemp -d)/motion-tests.exe"
mcs -out:"$OUT" "$BODY" MotionControllerTests.cs
mono "$OUT"
