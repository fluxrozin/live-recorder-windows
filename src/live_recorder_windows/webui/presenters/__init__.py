"""画面ごとの表示用データ。素の dict・list・str・数値だけを返し、HTMLやCSSクラスを持たない（QML への配慮 Q-1）。

読取は web.py の読取モデル（Web の dashboard_activity・home_attention・streamers_model など）を使い、
ここでは画面の形への組み替えと状態の判定（status.py）だけを行う。
"""
