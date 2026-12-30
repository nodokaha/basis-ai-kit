# 身体の動き

原則：**判断はAI、身体層は補間・実行のみ、無指令は静止**。
ロボット業界の分け方で言うと、AI＝行動木／プランナ、身体層＝ローカル
コントローラ＋速度スムーザ、に当たる。

## 1. 課題

| 項目 | 素朴な実装 | 問題 |
|---|---|---|
| 移動速度 | 等速1.4m/s直進（3D直線） | 発進・停止が速度の段差（無限ジャーク）。滑って見える |
| 加減速 | なし。到達半径0.05mで瞬間停止 | 止まり方がロボット的でなく、到達直前まで全速 |
| 回転 | 体ヨーはface/look_atのみ。move_to単独では進行方向を向かない | 横滑り・後ろ歩きになり得る。頭は指数イージング（tau頭0.25s/体1.6s、首4割）で良好 |
| 歩行アニメ | 立ちポーズ＋アイドル揺れのみ、移動と無関係 | 足が地面と同期せずスケートする |
| 経路 | 単一点のみ、直線 | 障害物を回るにはAIが逐次move_toを打つしかない |
| 停止 | **キャンセル手段が無い**（モード切替のみ） | 途中で止められない |
| 衝突・対人 | なし。ピアをすり抜ける | 人に全速で突っ込む |
| 到達判定 | 残距離≤0.05mでスナップ、arrived報告 | 判定自体は妥当。wait_seconds収束済み |
| 視線安定 | 指数イージング＋クランプ65°/35°、移動追随誤差最大2.6°実測 | 良好。今回は触らない |
| テレメトリ | 位置・残距離・arrivedのみ | 速度・減速理由がAIに見えない |

静的障害物については、コンソール身体層はワールド形状を持たない
（コリジョン情報がワイヤに無い）ため、**回避は原理的に不可能**。
できるのはAIが経路（ウェイポイント）を選ぶことと、ピア位置だけは
追跡できているので対人の減速だけは実行層で守れること。

## 2. ロボット業界から採ったもの／採らなかったもの

### 採った
- **速度プロファイル（台形／S字、ジャーク制限）**：産業ロボットの
  軌道生成の基本。加速度の段差＝ジャーク衝撃を避けるため加速度自体を
  ランプさせる。v_max=1.4m/s、a_max=1.0m/s²、j_max=4m/s³。
- **Nav2 Regulated Pure Pursuit**：速度比例の先読み点（carrot）、
  曲率・接近時の速度規制、rotate-to-heading、最小接近速度。
  ウェイポイント列を角で止まらず丸く回る。
- **Nav2の層分け**：プランナ／行動木（＝AI）とコントローラ／速度
  スムーザ（＝身体層）の分離。身体層に経路選択を戻さない根拠。
- **近接規制（proxemics）**：社会ロボットの個人空間（Hall: 親密
  0–0.45m、個人0.45–1.2m）。ピア前方2.0mから減速し、目標スタンドオフ
  0.55mで止まる。**減速・停止のみで、迂回はしない**（迂回は判断）。
  減速中は`slowedByPeer`でAIへ報告し、AIが経路を変えるか決める。
- **歩行位相（gait clock）**：二足歩行制御の位相信号。位相は時間でなく
  **移動距離**で進める（phase += 距離/歩幅1.25m）ので、加減速しても
  足と地面が同期する。振幅は速度に追随し、停止でフェードアウト。
- **セグメントブレンディング**：産業ロボットの経路ブレンド同様、
  移動中の再指令で速度をリセットしない。

### 採らなかった（理由付き）
- **MPC / MPPI**：候補軌道のサンプリング最適化は、コストマップ
  （障害物地図）があって初めて意味を持つ。形状情報が無い現状では
  過剰で、判断の身体層への移転にもなる。ワールド形状が取れる
  ようになったら再検討。
- **ORCA（相互速度障害物）**：迂回方向を身体層が選ぶ＝判断の移転。
  人間相手では相手も避ける前提も成り立たない。減速のみのガバナで代替。
- **自己位置推定（AMCL等）**：Basisでは自位置は真値が取れる。不要。
- **行動木の身体層実装**：行動木はAI側（System2/Jev）の仕事。
  身体層は成功/失敗/減速理由を返すだけにする。
- **視覚サーボ**：seeは撮影0.3〜0.7s＋VLM秒単位で、実時間制御には
  遅すぎる。AIが画像を見てウェイポイントを選ぶ形が正しい。

## 3. 実装

- `Client/MotionController.cs`（依存なし純粋クラス）：
  ジャーク制限プロファイル、制動曲線接近、regulated pure pursuit、
  rotate-to-heading（75°超で先に回る）、ピアガバナ、歩行位相、
  停止（減速停止）、再指令ブレンド。
- `GazeController`：StepMovementをMotionControllerへ委譲。
  look/face意図が無いときだけ体が進行方向を向く（明示意図が常に優先）。
  鮮度2秒以内のピア位置をガバナへ供給。
- `FakePoseGenerator`：歩行スイング（上腿±24°、膝、腕の逆スイング±16°、
  足首）を位相・振幅でブレンド。振幅0では立ちポーズと完全一致。
- `MovementSender`：歩行ボブ（約2cm、1周期2回）をワイヤコピーにのみ。
- BotControl：`move_path x,y,z;x,y,z`、`stop`。pos/gazeに
  speedMps・heading・slowedByPeer・gaitPhase/Amp・waypoints。
- MCP：`move_path`（ウェイポイント配列）、`stop`ツール。
  move_toの説明に実行方式とガバナを明記。


## 出典
- Nav2 Regulated Pure Pursuit: https://docs.nav2.org/jazzy/configuration_and_development/configuration_guide/controller_plugins/configuring_regulated_pp/
- Nav2 MPPI Controller: https://docs.nav2.org/rolling/configuration_and_development/configuration_guide/controller_plugins/mppi_controller/configuring_mppic/
- 速度プロファイル（台形/S字）: https://www.motion.engineering/learn/motion-profiles/
- ORCA: https://gamma.cs.unc.edu/ORCA/publications/ORCA.pdf
- proxemics zones: https://mdpi-res.com/d_attachment/electronics/electronics-14-03704/article_deploy/electronics-14-03704.pdf
- 歩行位相・MPC歩行: https://kinemata.ahsandev.site/docs/humanoids/locomotion
