# 手足を動かす：経路調査とジェスチャ試作（2026-12-24）

owner「手足動かさせたかったらどうすればいい？」への回答。
原則は不変：**判断はAI、身体層は補間・実行のみ、無指令は静止**。

## 1. 結論（先に）

手足は既にワイヤに乗っている。プロトコルボットは毎フレーム
**21ボーン（脊柱・首・頭・肩・上腕・前腕・手・大腿・下腿・足・つま先）
＋指10本のcurl/splay**を generic 空間（解剖学フレーム、Tポーズ＝単位）
で送っていて、受信側クライアントが実アバターの骨格へ写像する。
足りなかったのは経路ではなく**意図**：立ちポーズ＋アイドル＋歩行
スイングしか無く、「手を挙げる」を命じる手段が無かった。

そこで関節空間ジェスチャ・プリミティブを実装した（§4）：
`gesture wave / raise_hand / point / bow / clap / arms_up / kick`。
MCPツール `gesture` として公開済み。実画面検証は §5。

## 2. 本家調査（骨格・IK・FBT・同期・behaviour/comms）

- **骨格・同期**：Humanoid 骨格。アバターフレームは hips 位置・回転、
  21ボーン回転（smallest-three 圧縮、DOF別ビット配分）、指は
  v47以降 curl/splay チャネル、hips ローカル差分、スケール。
  High品質では末尾に **end-effector アンカー35バイト**（両手・両足の
  hipsローカル位置＋姿勢＋マスク）が付き、受信側が two-bone IK で
  手足先をその位置へ寄せる（`BasisAvatarEndEffectors` /
  `BasisRemoteLimbIK`、サーバ設定 `EndEffectorIKDisabled` で全体停止可）。
  スイベル（肘・膝の向き）は同期済みFK肢から取る。
- **ローカルIK/FBT**：Eerie Movement ソルバ（Burst）が脊柱・腕・脚を
  解く。SteamVR/OpenXR トラッカー（hips・chest・足・つま先・下腿・肩・
  前腕）を constellation キャリブレーションで割り当てる。
  つまり本家の想定入力は「トラッカー姿勢→IK→ボーン」だが、
  **ワイヤに出るのはボーン回転**なので、ボットがボーンを直接書けば
  トラッカー無しで同じ見た目になる。
- **behaviour / comms**：AdditionalAvatarData はアバター内 behaviour
  並び順への配送で、表情コードに普遍セマンティクスは無い（F-014実証）。
  HVR Comms は顔・目トラッキング等の変数体系。手足を動かす用途では
  ボーン経路が正規で、behaviour 経由はアバター側組み込みが前提になる。
- **authored motion**：アバター/プロップ側の手続き運動
  （振動・回転・チェーン）。自アバターに仕込めば再生できるが、
  その場の意図で動かす用途には向かない。

出典：
- https://basisvr.org/features.html （Full-Body IK / Synced Avatars）
- https://docs.basisvr.org/en/docs/controls/full-body-tracking
- https://docs.basisvr.org/en/docs/avatar/constraints （Two-bone IK等）
- ローカル本家ソース：unity-vm/basis-client/Packages/com.basis.framework
  （BasisAvatarEndEffectors.cs、BasisRemoteBoneDriver.cs）、
  body 側 BasisBoneRotationCompression.cs / FakePoseGenerator.cs

## 3. 経路比較

| 経路 | 仕組み | 長所 | 短所 | 判定 |
|---|---|---|---|---|
| ①プロトコルボットからボーン送信 | FakePoseGenerator の角度を上書き | 既存身体のまま、どのアバターでも効く、指まで動く | 関節角を自分で設計、実アバター比率差は受信側任せ | **採用** |
| ②改造クライアントでIK/アニメ駆動 | SeeViewプレイヤー側で手先目標→IK | 手先位置で指定できる | プレイヤーは撮影専用identity、身体と二重化、常駐が重い | 将来（手先指定が要るとき） |
| ③アバター側behaviour組み込み | 専用behaviourがコード→アニメ | 表情と一括で作り込める | アバター毎に組み込み必須、汎用性なし | 表情用に保留（F-014） |
| ④end-effectorアンカー送信 | 手足先位置＋姿勢をHigh末尾へ | 受信側IKが肘膝を解く、手先精度が高い | FK肢と整合しないとスイベルが暴れる、High品質のみ | 次段候補（指差し先・握手） |

## 4. 試作実装（ロボット業界との対応）

- `Avatar/GestureController.cs`（新規、依存なし）：モーションプリミティブ
  ライブラリ。AIが名前と長さを選び、身体層は関節角軌道を補間するだけ
  （産業ロボットの「モーションプリミティブ＋軌道生成」、MoveIt の
  joint-space trajectory と同じ分け方）。
- 包絡：smoothstep で0.35秒フェードイン／最後0.45秒フェードアウト。
  関節速度が両端で0になる＝移動のジャーク制限プロファイルの関節版。
- プリミティブ：wave（右腕上げ＋前腕振動2Hz＋開いた手）、raise_hand、
  point（右腕前方＋人差し指だけ伸ばす）、bow（脊柱チェーン屈曲）、
  clap（両腕前方＋肘ポンプ）、arms_up、kick（右脚スイング＋膝）。
  左右の符号は generic 空間の鏡像規約（Y/Z反転）で設計。
- 重ね方：立ちポーズ＋歩行スイングの上に、名指し関節だけブレンド。
  歩きながら手を振れる。指curlも上書き（waveは開く、pointは指す）。
- 制御口：BotControl `gesture <name> [秒]` / `gesture off`、
  posテレメトリに `limbGesture` / `limbGesturePeak`。
  MCPツール `gesture` 新設。
- 未実装の次段：手先目標指定（2ボーンIKを身体層で解くか
  end-effectorアンカー④）、関節角の直接指定ツール、座る/しゃがむ
  （hips差分チャネル）、表情との同期。

## 5. 検証

- シミュレーション（出荷コードそのもの、mcs+mono）：
  `motion/run-gesture-tests.sh` **23/23 PASS**。包絡の両端0・単調、
  wave到達140°・肘振動幅68°、左右鏡像、指上書き、キャンセル、
  未知名前拒否、長さクランプ。
- 4301実機＋実画面録画：`motion/rehearse_gesture4301.py`、
  **32/32 PASS**（2回とも）。全プリミティブ accepted→active
  （peak包絡1.0）→expired、キャンセル、未知名前拒否。
  録画 basis-recording/agentmcp-gesture.mp4、フレーム
  basis-recording/unity-run-gesture/（montage.jpg）。
  目視：idle両腕下→wave/raise_hand片腕が横へ上がる→arms_up両腕横→
  bow前傾。**ただし腕上げは頭上まで行かず水平付近で止まって見える**
  （140〜162°指令でも水平）。受信側ソフト制限かプレースホルダ
  リグの写像かは未切り分け。実アバターで要確認。
- 留保：プレースホルダアバターは腕状のフィンのみで脚が無い。
  腕上げの見え方は確認できるが、肘・指・脚の符号と振幅は
  実アバター目視が残る（歩行スイングと同じ留保）。

## 6. 次の一手（ownerの判断待ち）

1. 実アバターで目視（owner在室の段階Bと合わせて、手を振って挨拶）
2. 常駐への反映判断（bot-gestureはテスト用コピー、常駐4299未反映）
3. 手先指定（point先を座標で、握手、物を指す）＝経路④ or 身体層IK
4. 自動応答への接続（挨拶でwave、相槌でnod＋小さくwave等。
   判断はAI/Jev側、身体は実行のみ）
