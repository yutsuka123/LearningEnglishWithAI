"""SQLite database: connection management, schema, and seed data.

Uses the Python standard-library ``sqlite3`` module (no native build step),
so it works identically on Windows and macOS. The database file lives under
the data directory defined in :mod:`app.config`.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import date
from typing import Iterator

from .config import paths

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS content.words (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    english       TEXT    NOT NULL,
    japanese      TEXT    NOT NULL,
    part_of_speech TEXT   DEFAULT '',
    example       TEXT    DEFAULT '',
    mastery       INTEGER NOT NULL DEFAULT 0,   -- 0..100
    last_studied  TEXT,                          -- ISO date
    level         TEXT    DEFAULT '',            -- 600/700/800 等
    domain        TEXT    DEFAULT '',            -- 宗教/文学/口語/IT 等
    times_asked   INTEGER NOT NULL DEFAULT 0,
    times_correct INTEGER NOT NULL DEFAULT 0,
    -- Per-direction counters (英→日 / 日→英) for accuracy display.
    ask_en2ja     INTEGER NOT NULL DEFAULT 0,
    ok_en2ja      INTEGER NOT NULL DEFAULT 0,
    ask_ja2en     INTEGER NOT NULL DEFAULT 0,
    ok_ja2en      INTEGER NOT NULL DEFAULT 0,
    -- Forgetting-curve schedule (Leitner-style box + due date).
    review_level  INTEGER NOT NULL DEFAULT 0,
    next_review   TEXT,                          -- ISO date when due again
    created_at    TEXT    NOT NULL DEFAULT (date('now'))
);

-- Per-attempt log so we can award +5 only when BOTH directions are correct.
-- word_id has no REFERENCES: words lives in the attached `content` database
-- after the 2026-09-14 DB split, and SQLite foreign keys cannot cross
-- ATTACHed database files (see docs/TODO.md "DB分割の検討"). Cascade-delete
-- on word removal is handled explicitly in vocabulary.py's delete_word.
CREATE TABLE IF NOT EXISTS word_attempts (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    word_id   INTEGER NOT NULL,
    direction TEXT    NOT NULL,                  -- 'ja2en' | 'en2ja'
    correct   INTEGER NOT NULL,                  -- 0 | 1
    created_at TEXT   NOT NULL DEFAULT (datetime('now'))
);

-- Generic mastery-tracked categories for 会話/リーディング/ライティング/文学.
CREATE TABLE IF NOT EXISTS content.categories (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    area         TEXT    NOT NULL,   -- conversation/reading/writing/literature
    grp          TEXT    DEFAULT '', -- 日常会話 / ビジネス / IT / 旅行 ...
    name         TEXT    NOT NULL,
    mastery      INTEGER NOT NULL DEFAULT 0,
    last_studied TEXT,
    study_count  INTEGER NOT NULL DEFAULT 0,
    UNIQUE(area, grp, name)
);

-- Listening has extra fields (accent, weak areas, comprehension).
CREATE TABLE IF NOT EXISTS content.listening_topics (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source        TEXT NOT NULL,    -- 映画/ドラマ/YouTube/ニュース
    accent        TEXT DEFAULT '',  -- アメリカ英語 / イギリス英語
    comprehension INTEGER NOT NULL DEFAULT 0,  -- 0..100
    weak_areas    TEXT DEFAULT '',
    study_count   INTEGER NOT NULL DEFAULT 0,
    last_studied  TEXT,
    UNIQUE(source, accent)
);

-- Generated study materials (news / literature / reading passages, etc.).
CREATE TABLE IF NOT EXISTS materials (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    area        TEXT NOT NULL,      -- 'news' | 'reading' | 'literature' | ...
    field       TEXT DEFAULT '',    -- 経済/AI/IT/軍事/政治/文化 or category
    title       TEXT NOT NULL,
    body        TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One row per study session (the daily 学習履歴).
CREATE TABLE IF NOT EXISTS study_sessions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    study_date   TEXT NOT NULL DEFAULT (date('now')),
    content      TEXT DEFAULT '',   -- 今日学んだ内容
    accuracy     INTEGER,           -- 0..100, nullable
    weak_points  TEXT DEFAULT '',
    next_topic   TEXT DEFAULT '',
    new_words    TEXT DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Mini-phrases (ミニフレーズ): short useful expressions, mastery-tracked
-- the same way as words (both directions + forgetting curve).
CREATE TABLE IF NOT EXISTS content.phrases (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    english      TEXT NOT NULL,
    japanese     TEXT NOT NULL,
    scene        TEXT DEFAULT '',   -- 日常 / 映画 / ニュース ...
    mastery      INTEGER NOT NULL DEFAULT 0,
    last_studied TEXT,
    study_count  INTEGER NOT NULL DEFAULT 0,
    times_asked   INTEGER NOT NULL DEFAULT 0,
    times_correct INTEGER NOT NULL DEFAULT 0,
    ask_en2ja     INTEGER NOT NULL DEFAULT 0,
    ok_en2ja      INTEGER NOT NULL DEFAULT 0,
    ask_ja2en     INTEGER NOT NULL DEFAULT 0,
    ok_ja2en      INTEGER NOT NULL DEFAULT 0,
    review_level  INTEGER NOT NULL DEFAULT 0,
    next_review   TEXT
);

-- 単語の複数分野タグ付け（§B17・論点1-a）。words.domain は「主分類」
-- として残したまま、同じ意味で複数分野に該当する語をここに追加登録する
-- （例: engagement を「恋愛」を主分類にしつつ「冠婚葬祭」にもタグ付け）。
-- 「同綴りだが意味が違う語」(agentのIT用語/スパイ用語等)は、この仕組みでは
-- なく別々のwords行として登録する(§論点1-b、resolve API側で対応)。
CREATE TABLE IF NOT EXISTS content.word_domain_tags (
    word_id    INTEGER NOT NULL REFERENCES words(id) ON DELETE CASCADE,
    domain     TEXT    NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (word_id, domain)
);

-- 未ログイン訪問者向けランディング(このアプリについて)ページのアクセス
-- ログ（2026-08-11・B1着手前の状況把握用）。IPで同一人物かどうかの
-- 目安を付ける（厳密な識別ではないが最低限の可視化には十分）。
-- 2026-08-20〜: kind列を追加し、ページ閲覧('visit'・pathに実際のパス)に
-- 加えて新規登録の試行('signup'・successに成否)も同じテーブルに記録する
-- ようにした（管理画面「未登録アクセス状況」の「登録しようとしたか」用）。
CREATE TABLE IF NOT EXISTS logs.landing_visits (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ip         TEXT    DEFAULT '',
    path       TEXT    DEFAULT '',
    user_agent TEXT    DEFAULT '',
    kind       TEXT    NOT NULL DEFAULT 'visit',
    success    INTEGER,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS logs.idx_landing_visits_ip
    ON landing_visits(ip);

-- IPごとの位置情報キャッシュ（2026-08-20・外部ジオロケーションAPIの
-- 結果を保存し、同じIPへの再問い合わせを避ける。private/loopback等は
-- 対象外＝行自体を作らない）。org はISP/ホスティング事業者名（「サーバー
-- 会社もしくは名前」表示に使う。空ならhostname(PTR逆引き)にフォール
-- バック）。fetched_atは再取得の要否判断に使う想定（現状は無期限
-- キャッシュ・必要になれば期限判定を追加）。
CREATE TABLE IF NOT EXISTS logs.ip_geo_cache (
    ip         TEXT PRIMARY KEY,
    country    TEXT DEFAULT '',
    region     TEXT DEFAULT '',
    city       TEXT DEFAULT '',
    org        TEXT DEFAULT '',
    hostname   TEXT DEFAULT '',
    error      TEXT DEFAULT '',
    fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ログイン試行ログ（成功/失敗とも記録・管理画面のログ確認用・
-- 2026-08-13ユーザー要望）。失敗ロックの判定(auth.login_locked)は
-- 従来通りメモリ上のカウンタで行い、こちらは可視化専用の記録。
CREATE TABLE IF NOT EXISTS logs.login_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    username   TEXT    NOT NULL,
    ip         TEXT    DEFAULT '',
    hostname   TEXT    DEFAULT '',
    success    INTEGER NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- phrase_id has no REFERENCES: phrases lives in the attached `content`
-- database (see word_attempts comment above for the same reasoning).
CREATE TABLE IF NOT EXISTS phrase_attempts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    phrase_id  INTEGER NOT NULL,
    direction  TEXT    NOT NULL,
    correct    INTEGER NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- AI token usage + estimated cost, one row per call (§ usage/cost display).
CREATE TABLE IF NOT EXISTS ai_usage (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    model         TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd      REAL NOT NULL DEFAULT 0,
    feature       TEXT DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Free-conversation log (used so the level judge can see real production).
CREATE TABLE IF NOT EXISTS conversation_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    role       TEXT NOT NULL,      -- 'user' | 'assistant'
    content    TEXT NOT NULL,
    mode       TEXT DEFAULT '',    -- 'free' | scene name
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Key/value store: decay bookkeeping, API key override, etc.
CREATE TABLE IF NOT EXISTS app_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- 単語帳(デッキ): 分野/レベル等で作る自分用の単語セット。設定は JSON。
CREATE TABLE IF NOT EXISTS decks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL,
    settings   TEXT    DEFAULT '{}',   -- 出題方向/合格回数/SRS/出題数 等
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
-- word_id has no REFERENCES: words lives in the attached `content` database
-- (see word_attempts comment above). Cascade-delete on word removal is
-- handled explicitly in vocabulary.py's delete_word.
CREATE TABLE IF NOT EXISTS deck_words (
    deck_id INTEGER NOT NULL REFERENCES decks(id) ON DELETE CASCADE,
    word_id INTEGER NOT NULL,
    PRIMARY KEY (deck_id, word_id)
);
-- デッキ別の進捗（N回正解で done。グローバルの mastery とは別管理）。
CREATE TABLE IF NOT EXISTS deck_progress (
    deck_id       INTEGER NOT NULL REFERENCES decks(id) ON DELETE CASCADE,
    word_id       INTEGER NOT NULL,
    correct_count INTEGER NOT NULL DEFAULT 0,
    done_at       TEXT,
    PRIMARY KEY (deck_id, word_id)
);

-- フレーズ帳(deckのフレーズ版・2026-08-09)。分野の代わりにscene、単語の
-- 代わりにphraseで、decks/deck_words/deck_progressと全く同じ構造にする。
CREATE TABLE IF NOT EXISTS phrase_decks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name       TEXT    NOT NULL,
    settings   TEXT    DEFAULT '{}',
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
-- phrase_id has no REFERENCES: phrases lives in the attached `content`
-- database (see word_attempts comment above). Cascade-delete on phrase
-- removal is handled explicitly in phrases.py's delete_phrase.
CREATE TABLE IF NOT EXISTS deck_phrases (
    deck_id   INTEGER NOT NULL REFERENCES phrase_decks(id) ON DELETE CASCADE,
    phrase_id INTEGER NOT NULL,
    PRIMARY KEY (deck_id, phrase_id)
);
CREATE TABLE IF NOT EXISTS phrase_deck_progress (
    deck_id       INTEGER NOT NULL REFERENCES phrase_decks(id) ON DELETE CASCADE,
    phrase_id     INTEGER NOT NULL,
    correct_count INTEGER NOT NULL DEFAULT 0,
    done_at       TEXT,
    PRIMARY KEY (deck_id, phrase_id)
);

-- Generated TTS audio, keyed by item (番号) + kind + voice. Lets repeated
-- playback be free (no API token) and supports DB(BLOB) storage as an
-- alternative to on-disk files (AUDIO_STORAGE=db|hybrid). One row per
-- (item_type, item_id, kind, voice).
CREATE TABLE IF NOT EXISTS content.audio_blobs (
    item_type  TEXT    NOT NULL,   -- 'word' | 'phrase'
    item_id    INTEGER NOT NULL,
    kind       TEXT    NOT NULL,   -- 'word' | 'example' | 'phrase'
    voice      TEXT    NOT NULL,   -- 'ash' | 'nova' ...
    mp3        BLOB    NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (item_type, item_id, kind, voice)
);

-- ===== マルチユーザー化（§A）=====================================
-- コンテンツ(words/phrases/materials/audio)は全員共有のまま、進捗だけ
-- user 別に分離する。ローカル単一ユーザーは owner(id=1) に集約され、
-- MULTIUSER=0 のときは自動 owner ログインで従来どおり無認証で動く。
CREATE TABLE IF NOT EXISTS users (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    username            TEXT    NOT NULL UNIQUE,
    password_hash       TEXT    NOT NULL DEFAULT '',  -- pbkdf2$...（空=未設定）
    role                TEXT    NOT NULL DEFAULT 'user',  -- 'admin' | 'user'
    is_active           INTEGER NOT NULL DEFAULT 1,
    display_name        TEXT    DEFAULT '',
    email               TEXT    DEFAULT '',   -- 将来のメール/2FA用（任意）
    -- AI利用ガード（per-user）。NULL/0 ならグローバル既定にフォールバック。
    daily_cost_cap_usd   REAL,
    monthly_cost_cap_usd REAL,
    -- 前払いチャージ残高（¥）。日次/月次の無料枠とは別管理。枠に到達した後の
    -- 利用でのみ消費される（NULL/0 なら枠到達で停止）。
    balance_jpy         REAL,
    -- 禁止用語の許可（§E）。既定0=不可。1で表示/出題を許可。
    allow_banned        INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- 単語の進捗（per-user）。words 本体の mastery/SRS 列の置き換え先。
-- word_idにはREFERENCESを付けない: wordsはATTACH先の`content`データベース
-- にあり、SQLiteの外部キーはATTACH間を跨げないため(word_attempts上の
-- コメント参照)。単語削除時のカスケードはvocabulary.pyのdelete_wordで
-- 明示的に処理する。
CREATE TABLE IF NOT EXISTS user_word_progress (
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    word_id       INTEGER NOT NULL,
    mastery       INTEGER NOT NULL DEFAULT 0,
    last_studied  TEXT,
    times_asked   INTEGER NOT NULL DEFAULT 0,
    times_correct INTEGER NOT NULL DEFAULT 0,
    ask_en2ja     INTEGER NOT NULL DEFAULT 0,
    ok_en2ja      INTEGER NOT NULL DEFAULT 0,
    ask_ja2en     INTEGER NOT NULL DEFAULT 0,
    ok_ja2en      INTEGER NOT NULL DEFAULT 0,
    review_level  INTEGER NOT NULL DEFAULT 0,
    next_review   TEXT,
    -- 「完全に覚えた」フラグ(2026-08-18)。1のときは忘却曲線の対象から
    -- 除外される(apply_forgetting_decayが減衰させない)。「解除」で0に戻す。
    perfect       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, word_id)
);

-- 「詳細plus」(単語詳細の有料級コンテンツ・2026-09-26)を開いた記録。UNIQUE(user_id, word_id)=同じ語は初回だけ
-- 課金/お試し枠を消費する(app/services/word_plus.py)。word_idはwords(ATTACH先content)を指すためREFERENCESは付けない。
CREATE TABLE IF NOT EXISTS word_plus_unlocks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    word_id     INTEGER NOT NULL,
    kind        TEXT    NOT NULL,               -- 'trial'(無料お試し) | 'paid'(0.25pt課金)
    charged_jpy REAL    NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, word_id)
);
CREATE INDEX IF NOT EXISTS idx_word_plus_unlocks_user ON word_plus_unlocks(user_id, kind);

-- リーディング/リスニング教材の学習履歴（per-user）。教材本文・音声は共有、
-- 既読/覚えた(mastery)だけ user 別。
CREATE TABLE IF NOT EXISTS user_material_progress (
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    material_id  INTEGER NOT NULL REFERENCES materials(id) ON DELETE CASCADE,
    mastery      INTEGER NOT NULL DEFAULT 0,
    last_studied TEXT,
    PRIMARY KEY (user_id, material_id)
);

-- 会話/読/書/文学カテゴリの習熟度（per-user）。カテゴリ名自体(area/grp/name)は
-- 共有、習熟度だけ user 別（旧: categories.mastery 直書きは全員で共有/混在
-- していたバグのため2026-08-08に分離）。
-- category_idにはREFERENCESを付けない: categoriesはATTACH先の`content`
-- データベースにあるため(word_attempts上のコメント参照)。カテゴリ削除
-- 機能は現状無いため、明示カスケードの追加は不要(将来削除機能を作る際は
-- 要対応)。
CREATE TABLE IF NOT EXISTS user_category_progress (
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    category_id  INTEGER NOT NULL,
    mastery      INTEGER NOT NULL DEFAULT 0,
    last_studied TEXT,
    study_count  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, category_id)
);

-- リスニングトピックの理解度（per-user）。トピック自体(source/accent)は
-- 共有、理解度・弱点メモだけ user 別（同上の理由で分離）。
-- topic_idにはREFERENCESを付けない: listening_topicsはATTACH先の`content`
-- データベースにあるため(word_attempts上のコメント参照)。トピック削除
-- 機能は現状無いため、明示カスケードの追加は不要(将来削除機能を作る際は
-- 要対応)。
CREATE TABLE IF NOT EXISTS user_listening_progress (
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    topic_id      INTEGER NOT NULL,
    comprehension INTEGER NOT NULL DEFAULT 0,
    weak_areas    TEXT DEFAULT '',
    study_count   INTEGER NOT NULL DEFAULT 0,
    last_studied  TEXT,
    PRIMARY KEY (user_id, topic_id)
);

-- per-user 設定（端末非依存。ブラウザlocalStorageの同期先）。JSON文字列。
CREATE TABLE IF NOT EXISTS user_settings (
    user_id   INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    settings  TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- user_settingsの変更前スナップショット(直近3件・2026-08-19)。設定の
-- 誤操作/バグからの復旧用。上書きのたび古い値をここへ退避し、4件目
-- 以降は古い順に削除する
-- (app/routers/system.pyの_save_user_settings)。
CREATE TABLE IF NOT EXISTS user_settings_backups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    settings   TEXT    NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_user_settings_backups_user
    ON user_settings_backups(user_id, created_at);

-- フレーズの進捗（per-user）。
-- phrase_idにはREFERENCESを付けない: phrasesはATTACH先の`content`
-- データベースにあるため(word_attempts上のコメント参照)。フレーズ削除時
-- のカスケードはphrases.pyのdelete_phraseで明示的に処理する。
CREATE TABLE IF NOT EXISTS user_phrase_progress (
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    phrase_id     INTEGER NOT NULL,
    mastery       INTEGER NOT NULL DEFAULT 0,
    last_studied  TEXT,
    study_count   INTEGER NOT NULL DEFAULT 0,
    times_asked   INTEGER NOT NULL DEFAULT 0,
    times_correct INTEGER NOT NULL DEFAULT 0,
    ask_en2ja     INTEGER NOT NULL DEFAULT 0,
    ok_en2ja      INTEGER NOT NULL DEFAULT 0,
    ask_ja2en     INTEGER NOT NULL DEFAULT 0,
    ok_ja2en      INTEGER NOT NULL DEFAULT 0,
    review_level  INTEGER NOT NULL DEFAULT 0,
    next_review   TEXT,
    perfect       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, phrase_id)
);

-- チャージキー（BASE等で手売りする招待コードのセルフサービス償還用）。
-- key_id = 固定値4+ユニークID7+CRC1桁(常時表示可・伏字にしない)。
-- id(AUTOINCREMENT)をFeistel変換した値からユニークIDを作るため、id自体が
-- 事実上の連番シード。シークレット4桁は平文を保存せずハッシュのみ保持。
CREATE TABLE IF NOT EXISTS charge_keys (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    key_id          TEXT    NOT NULL UNIQUE,
    secret_hash     TEXT    NOT NULL,
    amount_jpy      INTEGER NOT NULL,
    pattern         TEXT    NOT NULL,
    created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
    used_at         TEXT,
    used_by_user_id INTEGER REFERENCES users(id)
);

-- 残高(balance_jpy)増減の台帳（2026-08-18・不正/入力ミスがあったとき
-- 「いつ・誰の残高が・何によって・いくら変わったか」を追跡できるようにする
-- 目的。auth.add_balance() を呼ぶ全経路（キー償還・管理者による手動調整）が
-- 必ず1行ずつ記録する。delta_jpyは符号付き（マイナス=減額調整）。
CREATE TABLE IF NOT EXISTS balance_ledger (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL REFERENCES users(id),
    delta_jpy      REAL    NOT NULL,
    balance_after  REAL    NOT NULL,
    reason         TEXT    NOT NULL,  -- 'charge_key_redeem' | 'admin_adjustment'
    note           TEXT    NOT NULL DEFAULT '',
    charge_key_id  INTEGER REFERENCES charge_keys(id),
    admin_user_id  INTEGER REFERENCES users(id),
    created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- チャージキー入力の試行ログ（成功/失敗とも・2026-08-19・ユーザー要望
-- 「キー関係は無期限でログを残す」。app.logはローテーション
-- (10MB×15世代)で古い分が消えるため、監査目的ではこちらのDBテーブルを
-- 正とする（pruneスクリプトの対象にも入れない＝無期限保持）。
-- result: 'redeemed'(成功) | 'used'(使用済み/失効済み)
--         | 'invalid'(存在しない/シークレット不一致・入力ミス含む)。
-- charge_key_idはkey_idがDB上の既存キーに一致した場合のみ埋まる
-- (redeemed/usedは常に埋まる。invalidはシークレット不一致なら埋まり、
-- key_id自体が存在しなければNULL)。key_id_hashは平文のキー番号を残さず
-- 「同じキーへの再試行か」を追えるようにするための一方向ハッシュ
-- (secretは含めない＝ハッシュからオフライン総当たりの近道にならない)。
CREATE TABLE IF NOT EXISTS charge_key_attempts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER REFERENCES users(id),
    ip             TEXT    DEFAULT '',
    result         TEXT    NOT NULL,
    charge_key_id  INTEGER REFERENCES charge_keys(id),
    key_id_hash    TEXT    DEFAULT '',
    created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_charge_key_attempts_user
    ON charge_key_attempts(user_id, created_at);

-- BASE注文フルフィルメントの操作ログ（2026-08-19・ユーザー要望「無期限で
-- 残す」）。base_orders自体は元々削除されない設計だが、「誰が/いつ」
-- 発行・配送済み・キャンセルにしたかは記録していなかったため追加する。
-- action: 'added'(注文追加・手入力) | 'synced'(BASE API自動検知)
--         | 'issued'(キー発行) | 'reissued'(再発行) | 'delivered'(配送済み)
--         | 'cancelled'(キャンセル)。admin_user_idは自動同期(synced)では
-- NULL(人手の操作ではないため)。
CREATE TABLE IF NOT EXISTS base_order_actions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id       INTEGER NOT NULL REFERENCES base_orders(id) ON DELETE CASCADE,
    action         TEXT    NOT NULL,
    admin_user_id  INTEGER REFERENCES users(id),
    note           TEXT    DEFAULT '',
    created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_base_order_actions_order
    ON base_order_actions(order_id, created_at);

-- PayPay決済テスト(app/routers/paypay_test.py)の構造化監査ログ
-- (2026-09-01・ユーザー要望「ログ・エラーハンドリングを充実させて万全を
-- 期す」)。これまではapp.log(テキストログ)のみで、コンテナ再作成
-- (docker compose up -d --build)のたびに直前の履歴が失われていた
-- (2026-09-01実例: ver1.2.33/1.2.34デプロイの合間にテスト決済2件の
-- ログが消える寸前だった)。DBに残すことで再作成後も履歴を追跡できる。
-- action: 'create' | 'details' | 'cancel' | 'refund'。
-- status: PayPay側のdata.status(CREATED/COMPLETED/FAILED/CANCELED等)、
-- または接続自体に失敗した場合は空文字（=okがFALSEの行を見ればわかる）。
CREATE TABLE IF NOT EXISTS paypay_actions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    action              TEXT    NOT NULL,
    admin_user_id       INTEGER REFERENCES users(id),
    merchant_payment_id TEXT    DEFAULT '',
    code_id             TEXT    DEFAULT '',
    payment_id          TEXT    DEFAULT '',
    amount_jpy          INTEGER,
    status              TEXT    DEFAULT '',
    ok                  INTEGER NOT NULL DEFAULT 1,
    note                TEXT    DEFAULT '',
    created_at          TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_paypay_actions_mpid
    ON paypay_actions(merchant_payment_id, created_at);
CREATE INDEX IF NOT EXISTS idx_paypay_actions_created
    ON paypay_actions(created_at);

-- PayPayでのpt購入(実課金導線・2026-09-01新設、app/routers/paypay_charge.py)。
-- 1回の購入試行=1行。`credited_at`がNULLの間は「まだpt未付与」を意味し、
-- ここに`UNIQUE(merchant_payment_id)`+「credited_atがNULLの行だけを対象に
-- 更新する」という原子的な操作(`UPDATE ... WHERE credited_at IS NULL`)を
-- 組み合わせることで、Webhookとredirect復帰が両方来ても・ユーザーが
-- 確認ボタンを連打しても、pt付与は構造的に1回しか起こらない
-- (app/services/charge_keys.pyのredeem_key関数と同じ考え方)。
-- status: PayPay側の最新のdata.status(CREATED/COMPLETED/FAILED/
-- CANCELED/REFUNDED等)。credited_atが埋まっているのに後で返金された
-- 場合もstatusだけ更新し、pt自体は自動では取り消さない(要:手動是正)。
CREATE TABLE IF NOT EXISTS paypay_payments (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id             INTEGER NOT NULL REFERENCES users(id),
    merchant_payment_id TEXT    NOT NULL UNIQUE,
    code_id             TEXT    DEFAULT '',
    payment_id          TEXT    DEFAULT '',
    amount_jpy          INTEGER NOT NULL,
    status              TEXT    NOT NULL DEFAULT 'CREATED',
    credited_at         TEXT,
    created_at          TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at          TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_paypay_payments_user
    ON paypay_payments(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_paypay_payments_pending
    ON paypay_payments(credited_at, created_at);

-- お問い合わせ・要望フォーム（2026-08-06・手動対応前提。自動振り分け等は
-- 将来検討）。管理者が一覧で確認し、status を手動で更新する運用。
CREATE TABLE IF NOT EXISTS inquiries (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    kind       TEXT    NOT NULL DEFAULT '要望',
    name       TEXT    NOT NULL DEFAULT '',
    email      TEXT    NOT NULL DEFAULT '',
    content    TEXT    NOT NULL,
    status     TEXT    NOT NULL DEFAULT '未対応',
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- 管理者専用の気づきメモ「メモ（管）」(2026-09-19・外出先で「音声が間違って
-- いた・訳を直したい」等をその場で記録し、あとで集計・検索するためのログ)。
-- 単語/フレーズ詳細画面と設定画面の管理者専用ボタンから追記のみ行う(本文の
-- 編集・削除は無し=ログ。対応状況statusだけ更新できる)。
-- ref_idはcontent DB(words/phrases)のIDだがATTACH間はFKを張れないためREFERENCES
-- 無し。語が後で直されても当時の内容が分かるようref_english/ref_japaneseに
-- スナップショットを持つ。
-- タグは別テーブル(1行1タグ)にして、`GROUP BY tag`での集計と
-- `WHERE tag = '音声'`での完全一致検索をSQLだけで(人間もAIも)できるようにする。
CREATE TABLE IF NOT EXISTS admin_memos (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    -- 記録した画面: word_detail | phrase_detail | settings
    source       TEXT    NOT NULL DEFAULT '',
    ref_kind     TEXT    NOT NULL DEFAULT '',  -- word|phrase|''(設定画面等)
    ref_id       INTEGER,                      -- words.id / phrases.id
    ref_english  TEXT    NOT NULL DEFAULT '',
    ref_japanese TEXT    NOT NULL DEFAULT '',
    body         TEXT    NOT NULL,
    -- 起票|対応済み|対応不要|ペンディング|クローズ (旧「未対応」は起票へ移行済み)
    status       TEXT    NOT NULL DEFAULT '起票',
    created_at   TEXT    NOT NULL DEFAULT (datetime('now')),  -- UTC
    resolved_at  TEXT    -- 対応済み/対応不要/クローズに初めて入った日時(UTC)
);
CREATE INDEX IF NOT EXISTS idx_admin_memos_ref
    ON admin_memos(ref_kind, ref_id);
CREATE INDEX IF NOT EXISTS idx_admin_memos_created
    ON admin_memos(created_at);
CREATE TABLE IF NOT EXISTS admin_memo_tags (
    memo_id INTEGER NOT NULL REFERENCES admin_memos(id) ON DELETE CASCADE,
    tag     TEXT    NOT NULL,
    PRIMARY KEY (memo_id, tag)
);
CREATE INDEX IF NOT EXISTS idx_admin_memo_tags_tag
    ON admin_memo_tags(tag);

-- 退会(アカウント削除)の申請ログ(2026-09-23・オーナー要望「設定に退会を
-- 設けましょう。退会理由を選択肢で聞く、自由記入欄を設ける」)。
-- 退会実行時、usersの行自体は残すが個人情報を匿名化する(username/
-- display_name/email/password_hashを消しis_active=0にする。決済記録
-- (paypay_payments/balance_ledger)は法令上の保存義務があるため残す
-- =プライバシーポリシー§9)。username_at_withdrawalは匿名化前のusernameの
-- スナップショット(管理者が退会理由を後から見るとき、誰の退会か分かる
-- ように)。reasonsは選択肢のkeyをカンマ区切りで保存(複数選択可)。
CREATE TABLE IF NOT EXISTS account_withdrawals (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id                INTEGER REFERENCES users(id) ON DELETE SET NULL,
    username_at_withdrawal TEXT    NOT NULL DEFAULT '',
    reasons                TEXT    NOT NULL DEFAULT '',
    detail                 TEXT    NOT NULL DEFAULT '',
    created_at             TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- パスワード再発行リンク(2026-10-04・ver1.5.12): パスワードを忘れた利用者に、管理者が本人確認のうえ発行する
-- 使い捨てのリンク(メール送信基盤が無い・使い捨てメールで登録した人も復旧できるように)。トークン本体は保存せず
-- sha256のハッシュだけを持つ(DBが漏れてもリンクとして使えない)。有効期限付き・1回限り・同じユーザーに新しく発行すると
-- 古いものは失効する。usedは再設定の完了、revokedは管理者の取り消しまたは再発行による失効。
CREATE TABLE IF NOT EXISTS password_reset_tokens (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    token_hash  TEXT    NOT NULL UNIQUE,
    created_by  INTEGER NOT NULL,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    expires_at  TEXT    NOT NULL,
    used_at     TEXT,
    revoked_at  TEXT,
    note        TEXT    NOT NULL DEFAULT '',
    used_ip_hash TEXT   NOT NULL DEFAULT ''   -- 使用時のIPの短縮ハッシュ(調査用・生のIPは保存しない)
);
CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_user
    ON password_reset_tokens(user_id, created_at);

-- BASE API連携のOAuthトークン保管（2026-08-18・注文自動検知用）。
-- 単一ショップ運用のため1行のみ想定(id=1固定)。平文で保持するが本テーブルは
-- 管理者専用API/内部処理からしか読めない(通常のuser向けAPIには一切露出しない)。
CREATE TABLE IF NOT EXISTS base_api_tokens (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    access_token  TEXT    NOT NULL,
    refresh_token TEXT    NOT NULL,
    expires_at    TEXT    NOT NULL,
    scope         TEXT    NOT NULL DEFAULT '',
    updated_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- BASE注文のフルフィルメント台帳（2026-08-09・チャージキーの手動/半自動
-- 配送を「見逃さない」ための管理用）。base_order_id はBASE APIまたは手入力で
-- 記録。charge_key_id は割り当てたキーの参照のみ（平文はここに保存しない・
-- 発行APIの応答で一度だけ返す）。status = pending / delivered / cancelled。
CREATE TABLE IF NOT EXISTS base_orders (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    base_order_id  TEXT    UNIQUE,
    amount_jpy     INTEGER NOT NULL,
    pt_to_grant    INTEGER NOT NULL,
    product_label  TEXT    NOT NULL DEFAULT '',
    buyer_name     TEXT    NOT NULL DEFAULT '',
    buyer_email    TEXT    NOT NULL DEFAULT '',
    charge_key_id  INTEGER REFERENCES charge_keys(id),
    status         TEXT    NOT NULL DEFAULT 'pending',
    note           TEXT    NOT NULL DEFAULT '',
    detected_at    TEXT    NOT NULL DEFAULT (datetime('now')),
    delivered_at   TEXT
);

-- 利用状況イベントログ（2026-08-17・管理画面の分析用）。ここがkind一覧の
-- 正（2026-09-18更新・従来この一覧が古くなり実態と食い違っていたため、
-- 「ログを一通り見直す」際はまずここを更新すること）。
-- クライアントから送れるのは POST /api/system/track 経由の
-- 'page'/'click'/'boot'/'leave'（2026-09-19〜boot/leave追加）のみ
-- （app/routers/system.pyのtrack_event()で制限。
-- 'play'等はサーバー側で実際に処理が成功した時だけtracking.log_event()
-- から直接書く設計＝クライアントが偽装できない）。
--   page:        category=タブID(例 'vocab') / label=タブの日本語名
--                (category='word_detail'/'phrase_detail' の場合のみ
--                 label=開いた単語/フレーズの英語表記)
--   click:       category=押されたときの画面(タブID) / label=ボタンの文言
--   play:        category=再生機能(例 'word'/'phrase'/'reading_tts'/
--                'listening_tts'/'tts'/'sample_*') / label=
--                'word:実際に再生したテキスト' 等(app/routers/learn.py。
--                2026-09-17〜テキストを含めるよう変更、旧データは
--                'word:声:速度'形式)
--   play_error:  (2026-09-17〜) 再生ボタンは押されたが音声を返せなかった
--                ケース。category=item_type、label='no_text:.../
--                no_charge:.../synth_fail:...'(app/routers/learn.py)
--   boot:        (2026-09-19〜) JS到達ビーコン。category='html'=ページの
--                インラインscriptが実行された(label=index/login/about・
--                value=そこまでのms)、category='app_ready'=SPAの初回go()
--                (value=ページ開始からのms)。操作ではないので利用状況の
--                件数集計からは除外して読む(app/routers/system.py
--                _UE_ACTION_ONLY)。
--   leave:       (2026-09-19〜) ページ離脱/非表示時のビーコン。
--                label=hidden/pagehide・value=ページ開始からの滞在ms。
--   word_domain: 単語の分野(words.domain)。category=分野名
--   phrase_scene: フレーズのシーン(phrases.scene)。category=シーン名
-- user_id は auth.current_user_id() をそのまま入れる（ゲストは疑似ユーザー
-- idが入るため、users.username='guest'等で判別可能）。集計はSQL側で
-- created_at/ip/user_id/category/labelを自由に組み合わせて行う。
CREATE TABLE IF NOT EXISTS logs.usage_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER,
    ip         TEXT    DEFAULT '',
    kind       TEXT    NOT NULL,
    category   TEXT    NOT NULL DEFAULT '',
    label      TEXT    NOT NULL DEFAULT '',
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS logs.idx_usage_events_kind
    ON usage_events(kind, created_at);
CREATE INDEX IF NOT EXISTS logs.idx_usage_events_ip ON usage_events(ip);

-- フロントエンドの未捕捉JS例外・APIエラーを記録する(2026-08-20発覚の
-- 「フロントのエラーがブラウザのコンソールにしか残らずサーバーからは
-- 見えない」穴への対応・2026-08-30)。static/js/error-report.jsの
-- window.onerror/unhandledrejectionと、static/js/api.jsのreq()/stream()
-- が非2xx応答や`{ok:false}`を検知した時(2026-09-18〜kind='api_error')の
-- 両方からPOST /api/system/client-errorで送られる。
CREATE TABLE IF NOT EXISTS logs.client_errors (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER,
    ip         TEXT    DEFAULT '',
    guest_sid  TEXT    DEFAULT '',
    -- 'jserror' | 'unhandledrejection' | 'api_error'(2026-09-18〜)。
    kind       TEXT    NOT NULL,
    message    TEXT    DEFAULT '',
    stack      TEXT    DEFAULT '',
    url        TEXT    DEFAULT '',
    line       INTEGER,
    col        INTEGER,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS logs.idx_client_errors_created
    ON client_errors(created_at);

-- 本番VPSのfail2ban(eigo専用jail)からの通知を記録する(2026-09-29・
-- オーナー要望「BANが起きたことを管理画面で見えるようにしたい」)。
-- ホスト側のeigo-f2b-auditスクリプトが、判定のたび(dryrun/実BANどちらも)
-- POST /api/system/admin/security-events(FAIL2BAN_NOTIFY_TOKENで認証)で送る。
-- mode='ban'=実際に遮断された(eigo-probe/eigo-ratelimited)。eigo-probe-trusted=信頼IPの探索の記録専用(2026-10-04)。
-- mode='dryrun'=検知しただけで遮断はしていない候補(eigo-loginflood/
-- eigo-loginfail・2026-09-29オーナー方針「実際にBANするかはしばらく様子見」)。
CREATE TABLE IF NOT EXISTS logs.security_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ip          TEXT    NOT NULL,
    jail        TEXT    NOT NULL,
    action      TEXT    NOT NULL,   -- 'ban' | 'unban'
    mode        TEXT    NOT NULL,   -- 'ban'(実際に遮断) | 'dryrun'(候補のみ)
    failures    INTEGER,
    bantime_seconds INTEGER,
    evidence    TEXT    DEFAULT '', -- 根拠(直近リクエストの要約・改行区切り)
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    reviewed_at TEXT,
    unban_requested_at TEXT,        -- 管理画面で「今すぐ解除」を押した時刻(ホスト側cronが処理)
    unban_done_at       TEXT
);
CREATE INDEX IF NOT EXISTS logs.idx_security_events_created
    ON security_events(created_at);
CREATE INDEX IF NOT EXISTS logs.idx_security_events_ip ON security_events(ip);

-- 怪しいアクセスの要約(2026-10-31・ver1.5.22)。Caddyのアクセスログは別コンテナにありアプリから
-- 読めないため、ホスト側のcron(eigo-f2b-suspects・5分毎)が直近24時間をIPごとに集計して
-- POST /api/system/security-suspects に送り、IPごとに上書きする(管理画面「怪しいアクセス」)。
--   probe       = 存在しないはずのURL(.env・wp-・.git等)を叩いた回数(eigo-probeと同じ判定)
--   authfail    = ログイン失敗(401/403)の回数
--   ratelimited = 429(回数制限)の回数
--   errors4xx   = その他の4xx(ログイン前の通常の401は数えない)
--   paths       = [{"m":メソッド,"p":パス(クエリなし),"s":ステータス,"n":回数}] 最大8件のJSON
--   exempt      = ホスト側で信頼IP/許可リストに当たった(ブロック不可)
--   dismissed_at = 「問題なし」にした時刻。これより後に新しいアクセス(last_seen)があれば再び出る。
-- 30日より古い行は取り込みのたびに削除する(IP保持期限360日より短い)。
CREATE TABLE IF NOT EXISTS logs.suspicious_access (
    ip           TEXT PRIMARY KEY,
    first_seen   TEXT NOT NULL,
    last_seen    TEXT NOT NULL,
    total        INTEGER NOT NULL DEFAULT 0,
    probe        INTEGER NOT NULL DEFAULT 0,
    authfail     INTEGER NOT NULL DEFAULT 0,
    ratelimited  INTEGER NOT NULL DEFAULT 0,
    errors4xx    INTEGER NOT NULL DEFAULT 0,
    paths        TEXT    NOT NULL DEFAULT '[]',
    ua           TEXT    NOT NULL DEFAULT '',
    exempt       INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    dismissed_at TEXT
);
CREATE INDEX IF NOT EXISTS logs.idx_suspicious_access_last
    ON suspicious_access(last_seen);

-- 怪しいアクセスの「日ごとの履歴」(2026-11-08・ver1.5.25・オーナー要望「過去にも同じIPで不審な動きが
-- あったか確認したい・表示がほしい」)。suspicious_accessは直近24時間の要約をIPごとに**上書き**する
-- ため、翌日以降は前日の動きが残らない。そこで取り込みのたびに「そのIPがどの日(日本時間の暦日)に
-- 怪しい動きをしたか」をここに積み、管理画面で『過去にも出ていたIP(再来)』が分かるようにする。
--   day          = 日本時間の暦日(YYYY-MM-DD)。24時間の窓がまたぐ2日のうち、最後に動いた日に件数を、
--                  最初に動いた日には印(件数0)を入れる。同じ日の再取り込みは各件数の最大値で更新。
--   probe 等     = suspicious_accessと同じ意味(その日の窓での件数)
--   last_seen    = この日に確認した最終時刻(UTC)。開始日の印だけ・旧記録で時刻不明ならNULL。
-- 30日で消えるsuspicious_accessと違い360日保持(IPの保持期限360日以内)。取り込み時に古い行を削除する。
-- 起動時に、いまあるsuspicious_accessの行も一度だけ取り込む(INSERT OR IGNORE=何度走っても同じ)。
CREATE TABLE IF NOT EXISTS logs.suspicious_access_days (
    ip          TEXT NOT NULL,
    day         TEXT NOT NULL,
    total       INTEGER NOT NULL DEFAULT 0,
    probe       INTEGER NOT NULL DEFAULT 0,
    authfail    INTEGER NOT NULL DEFAULT 0,
    ratelimited INTEGER NOT NULL DEFAULT 0,
    errors4xx   INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    last_seen   TEXT,
    PRIMARY KEY (ip, day)
);
CREATE INDEX IF NOT EXISTS logs.idx_suspicious_access_days_day
    ON suspicious_access_days(day);

-- 管理画面から手動で行うブロック(2026-10-31・ver1.5.22)。アプリは「このIPを・この期間」と
-- 記録するだけで、ホストのfail2ban(eigo-manual-*のjail)への反映はホスト側cron
-- (eigo-f2b-manual-sync・1分毎)が行う(アプリからホストのコマンドを直接実行する経路は作らない)。
--   duration   = '1h' | '24h' | '7d' | '30d' | 'permanent'
--   expires_at = UTC。永久はNULL
--   released_at = 解除(手動・置き換え・ホストが拒否)した時刻。NULLかつ期限内=有効
--   applied_at  = ホストがfail2banへ反映した時刻(NULLの間は「反映待ち」)
-- 有効な行のIPは生のまま保持する(ip_retentionの対象に入れない=ハッシュ化すると
-- ホスト側の突き合わせで解除扱いになりブロックが黙って外れるため)。解除/期限切れから
-- 360日を過ぎた行は取り込み時に削除する。
CREATE TABLE IF NOT EXISTS logs.manual_blocks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ip           TEXT NOT NULL,
    duration     TEXT NOT NULL,
    expires_at   TEXT,
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    created_by   TEXT NOT NULL DEFAULT '',
    released_at  TEXT,
    released_by  TEXT NOT NULL DEFAULT '',
    applied_at   TEXT,
    applied_note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS logs.idx_manual_blocks_ip ON manual_blocks(ip);

-- 広告費の実額(2026-09-19・計測設計フェーズ1 3-C)。管理画面「実収支」
-- から手入力する(Ads APIは使わない)。日付はJST暦日(YYYY-MM-DD)。実額が
-- ある日は実額、無い日は予算スケジュール(app/routers/system.pyの
-- AD_DAILY_BUDGET_SCHEDULE)で日割りした推定値にフォールバックする。
-- 追記・上書き専用(1日1ソース1行)の管理用テーブルで、prune対象外。
CREATE TABLE IF NOT EXISTS logs.ad_spend_daily (
    date       TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT 'google_ads',
    jpy        REAL NOT NULL DEFAULT 0,
    note       TEXT DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (date, source)
);

-- 日次スナップショット(2026-09-20・計測設計フェーズ2 3-F)。usage_events等の
-- 生ログは保持期間(usage_eventsは90日)を過ぎると消えるため、人間(自分・
-- ボットを除く)の日次集計値を別テーブルに恒久保存し、生ログをpruneしても
-- 過去の推移が変わらないようにする。集計値だけを持ち、IP・guest_sid・
-- user_id等の個人を特定できる値は一切保存しない。
--   date    : JST暦日(YYYY-MM-DD)
--   segment : 'all' / 'channel:<キー>' / 'device:<端末>' / 'page:<着地>' /
--             'referrer:<ホスト>' / 'utm_source:<値>' / 'feature:<種別:名前>'
--   metric  : 指標名(定義は app/services/growth_metrics.py の先頭コメント)
-- 書き込みは scripts/snapshot_growth_daily.py(cron)と
-- scripts/backfill_growth_daily.py のみ。1日分をまるごと入れ替える(冪等)。
CREATE TABLE IF NOT EXISTS logs.growth_daily (
    date        TEXT NOT NULL,
    segment     TEXT NOT NULL DEFAULT 'all',
    metric      TEXT NOT NULL,
    value       REAL NOT NULL DEFAULT 0,
    computed_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (date, segment, metric)
);

-- 登録日コホート×経過日ごとのアクティブ人数(2026-09-20・3-F)。
--   cohort_date: 登録日(JST)   offset_days: 登録日からの経過日数(0=当日)
--   span_days  : 1=その1日に活動した人数 / 7=offset_days〜+6日目のいずれか
--                に活動した人数(W1=offset7・W4=offset28の継続率用)
--   cohort_size: その登録日の登録人数(管理者/テスト/ゲストを除く)
--   active_users: 期間内に活動した人数(重複なし)
-- 人数だけを保存する(どのユーザーがいつ活動したかは残さない)。
CREATE TABLE IF NOT EXISTS logs.growth_cohort_daily (
    cohort_date  TEXT    NOT NULL,
    offset_days  INTEGER NOT NULL,
    span_days    INTEGER NOT NULL DEFAULT 1,
    cohort_size  INTEGER NOT NULL DEFAULT 0,
    active_users INTEGER NOT NULL DEFAULT 0,
    computed_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (cohort_date, offset_days, span_days)
);

-- ゲーム機能第一弾「クロスワード」のプレイセッション(2026-09-03・
-- テストユーザー+管理者限定公開)。puzzle_json にサーバー側の正解
-- (グリッド寸法・セル配置・クリュー一覧)を持たせ、japaneseは含めない
-- (word_idからwordsテーブルを都度引く。ステールデータ防止)。将来の
-- 全ユーザーランキング・自分の過去スコア振り返りも、この1テーブルへの
-- 集計クエリだけで実現できるよう score/status/created_at をトップ
-- レベル列にしてある。
CREATE TABLE IF NOT EXISTS crossword_sessions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    -- ゲスト(__guest__)は全員user_idを共有するため、user_id一致だけでは
    -- 個々のゲストを区別できない(2026-09-05・サンプルクロスワードを
    -- ゲストにも公開したことで表面化。app/main.pyのミドルウェアが発行する
    -- guest_sid Cookieで個別に区別する。ログイン済みユーザーは常に''。
    -- games.pyの_owned_session参照)。
    guest_sid     TEXT    NOT NULL DEFAULT '',
    source_type   TEXT    NOT NULL,              -- 'domain' | 'deck' | 'sample'
    source_ref    TEXT    NOT NULL DEFAULT '',    -- カンマ区切り分野名 or deck_id or sample_id
    -- 大分類(2026-09-06)。source_ref(分野)が空でもcategoryだけ指定
    -- されていれば大分類配下の全分野が対象、両方空なら全分野が対象
    -- (games.py _fetch_candidate_words参照)。一覧表示の短縮ラベル
    -- (_crossword_source_label)にも使う。
    category      TEXT    NOT NULL DEFAULT '',
    clue_mode     TEXT    NOT NULL DEFAULT 'always_ja',  -- 'always_ja'|'hints_only'
    -- クリューモードで決まる最終スコア倍率(2026-09-05・
    -- games.pyのCLUE_MODE_SCORE_MULTIPLIER参照。「ヒントの難易度」は
    -- 独立設定ではなくclue_mode自体が兼ねる、というユーザー指示に基づく)。
    score_multiplier REAL NOT NULL DEFAULT 1.0,
    -- 「最初から」(/restart)で同じ設定を再現するために保存する生成条件
    -- (2026-09-05)。source_type/source_ref/clue_modeと合わせて
    -- NewGamePayload一式を復元できるようにする。
    word_count     INTEGER NOT NULL DEFAULT 10,
    english_style  TEXT    NOT NULL DEFAULT 'fill_blank',
    japanese_style TEXT    NOT NULL DEFAULT 'simple',
    level_min      TEXT,
    level_max      TEXT,
    -- パズルの詰め方(2026-09-05)。1なら面積優先(コンパクトモード)。
    compact        INTEGER NOT NULL DEFAULT 0,
    -- 画面サイズを考慮した盤面形状(2026-09-06)。1なら作成時の画面幅/
    -- 高さ比に近い縦横比になるよう試みる(compactとは独立・両立可)。
    screen_fit     INTEGER NOT NULL DEFAULT 0,
    -- 不正解時の部分一致開示の甘さ(2026-09-05・'easy'|'normal'|'hard'。
    -- games.pyのPARTIAL_MATCH_THRESHOLD_BY_DIFFICULTY参照)。
    answer_difficulty TEXT NOT NULL DEFAULT 'normal',
    -- 保存(ピン留め、2026-09-05)。1なら_enforce_session_capの上限・
    -- 自動削除の対象から常に除外する(課金ユーザー限定機能)。
    pinned        INTEGER NOT NULL DEFAULT 0,
    puzzle_json   TEXT    NOT NULL,
    progress_json TEXT    NOT NULL DEFAULT '{}',
    score         INTEGER NOT NULL DEFAULT 0,
    status        TEXT    NOT NULL DEFAULT 'in_progress',  -- 'in_progress'|'completed'
    created_at    TEXT    NOT NULL DEFAULT (datetime('now')),
    completed_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_crossword_sessions_user
    ON crossword_sessions(user_id, created_at);

-- 集客用に一般公開する、事前に作り込んだ固定のサンプルクロスワード
-- (2026-09-05)。パズル内容は全ユーザー共通(その場生成ではない)なので
-- AI代・生成コストは初回作成時のみ(全ユーザー共有のsunkコスト)。
CREATE TABLE IF NOT EXISTS content.crossword_samples (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    title          TEXT    NOT NULL,
    description    TEXT    NOT NULL DEFAULT '',
    domains        TEXT    NOT NULL DEFAULT '',
    level_min      TEXT,
    level_max      TEXT,
    word_count     INTEGER NOT NULL,
    clue_mode      TEXT    NOT NULL DEFAULT 'always_ja',
    english_style  TEXT    NOT NULL DEFAULT 'fill_blank',
    japanese_style TEXT    NOT NULL DEFAULT 'simple',
    compact        INTEGER NOT NULL DEFAULT 0,
    puzzle_json    TEXT    NOT NULL,
    sort_order     INTEGER NOT NULL DEFAULT 0,
    is_active      INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- サンプルの「プレイ回数」上限判定用ログ(2026-09-05・無料ユーザー枠を
-- 使い切ったかどうかをCOUNT(DISTINCT sample_id)で判定する。同じサンプルの
-- 再プレイは新規消費にしない=games.pyの_sample_already_played参照)。
-- ゲストはuser_idを共有するためguest_sidで区別する(上記crossword_sessions
-- と同じ理由)。
-- sample_idにはREFERENCESを付けない: crossword_samplesはATTACH先の
-- `content`データベースにあるため(word_attempts上のコメント参照)。
-- サンプル削除機能は現状無いため、明示カスケードの追加は不要。
CREATE TABLE IF NOT EXISTS crossword_sample_plays (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    guest_sid   TEXT    NOT NULL DEFAULT '',
    sample_id   INTEGER NOT NULL,
    session_id  INTEGER,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_crossword_sample_plays_user
    ON crossword_sample_plays(user_id, sample_id);
CREATE INDEX IF NOT EXISTS idx_crossword_sample_plays_guest
    ON crossword_sample_plays(guest_sid, sample_id);

-- 無料登録ユーザーの「無料範囲外の語・フレーズ(事前作成済み音声)」1日の無料再生枠の消費記録
-- (2026-11-04・ver1.5.24)。1日=日本時間。(user_id, day, item_type, item_id)が一意=同じ語を同じ日に
-- 何度聴いても1件(音声の種別・声・速度は問わない)。件数の上限はaccess_tiers.OUTRANGE_FREE_DAILY_LIMIT。
-- 行は90日保持(効果測定用・§9の操作の記録の期間に合わせる)。消費時に自分の90日超の行を掃除する。退会時は auth_routes の _WITHDRAW_PERSONAL_TABLES で削除。
-- item_idはcontent DB(words/phrases)のIDなのでREFERENCESは付けない(ATTACH間はFKを張れない)。
CREATE TABLE IF NOT EXISTS outrange_free_plays (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    day         TEXT    NOT NULL,
    item_type   TEXT    NOT NULL,
    item_id     INTEGER NOT NULL,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, day, item_type, item_id)
);
"""


def _seed_phrases(conn: sqlite3.Connection) -> None:
    """Top-up: insert any seed phrase whose English isn't already present."""
    from .seed_data import PHRASES

    existing = {
        r["english"].lower()
        for r in conn.execute("SELECT english FROM phrases").fetchall()
    }
    new_rows = [p for p in PHRASES if p[0].lower() not in existing]
    if new_rows:
        conn.executemany(
            "INSERT INTO phrases (english, japanese, scene) VALUES (?, ?, ?)",
            new_rows,
        )


def get_connection() -> sqlite3.Connection:
    """Open a connection with sensible defaults (FK on, row dicts, WAL).

    2026-09-14 DB分割: 旧単一`vocabulary.db`をcontent(語彙等)/core(users・
    決済・単語帳・進捗等、この接続のmain)/logs(アクセスログ等)の3ファイルに
    分割した。`content`/`logs`をATTACHしておけば、SQLiteは未修飾の
    テーブル名をmain→ATTACH順で自動的に探すため、既存のクロスグループ
    JOIN(例: words JOIN user_word_progress)を含む大半のSQLは無修正で動く
    （docs/TODO.md「DB分割の検討」参照）。ATTACHは各PRAGMAより前に行う
    必要がある(PRAGMA journal_mode=WALは無修飾だとATTACH済み全DBに効くが、
    ATTACH**後**でないと新規ファイルに反映されないため)。
    """
    paths.ensure()
    conn = sqlite3.connect(paths.db_file)
    conn.row_factory = sqlite3.Row
    conn.execute("ATTACH DATABASE ? AS content", (str(paths.content_db_file),))
    conn.execute("ATTACH DATABASE ? AS logs", (str(paths.logs_db_file),))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    # WAL でも書き込みは同時に1本まで。busy_timeout 未設定(既定0)だと
    # 他の書き込みトランザクションと少しでも重なった瞬間に即
    # "database is locked" で失敗してしまう(2026-09-03発覚: クロス
    # ワード生成中のAIヒント呼び出し(バッチ数によっては数秒〜十数秒)が
    # トランザクションを開いたまま行われるため、その間に別リクエストが
    # 書き込もうとすると発生した。将来的にはAI呼び出しをDBトランザクション
    # の外に出すのが本筋だが、現状はテスト限定公開で同時書き込みの頻度が
    # 低いため、待ち時間を延ばして吸収する対症療法にとどめる)。
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    """Connection that commits on success and rolls back on error."""
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Seed data (categories from the requirements doc)
# ---------------------------------------------------------------------------

CONVERSATION_SEED = {
    "日常会話": [
        "挨拶", "買い物", "スーパー", "レストランの注文", "道案内",
        "電車", "ご近所さんとの会話",
    ],
    "外国人対応": [
        "道を聞かれたとき", "通してください", "聞き取れないとき",
        "ゆっくり話してほしい", "順路の説明", "写真を頼まれる",
    ],
    "旅行・出入国": [
        "入出国・税関", "空港", "ホテル", "観光", "両替・買い物",
    ],
    "ビジネス": [
        "一般会議", "プレゼン", "メール", "チャット", "電話", "雑談",
    ],
    "IT・開発": [
        "ソフトウェア開発", "組み込み開発", "ビルド", "ビルドエラー",
        "デバッグ", "開発会議", "AI", "API", "IT用語",
    ],
    "専門用語": [
        "機械系用語", "AI系用語", "AIへの指示で使う英語",
    ],
    "試験・進学": [
        "TOEIC頻出 (500-800)", "留学に必要な英語", "面接",
    ],
}

READING_SEED = {
    "一般": ["日常文書", "新聞", "雑誌"],
    "ビジネス": ["メール", "問い合わせ"],
    "IT": ["技術文書", "API仕様書", "エラーメッセージ", "ビルドログ"],
    "教養": ["歴史", "文化", "エンタメ", "科学"],
}

# News fields (topics + regions) the learner asked for.
NEWS_FIELDS = [
    "政治", "経済", "エンタメ", "軍事", "AI", "IT", "文化", "科学",
    "米国", "英国", "日本", "中国", "香港", "豪州", "ドイツ", "フランス",
]

# Accents to compare / practise (米語と英語 ほか).
ACCENTS = ["アメリカ英語", "イギリス英語", "オーストラリア英語"]

WRITING_SEED = {
    "": ["日常文章", "ビジネスメール", "IT文書", "技術仕様書"],
}

LITERATURE_SEED = {
    "": ["Shakespeare", "英文学", "古典文学"],
}

LISTENING_SEED = [
    ("映画", "アメリカ英語"),
    ("映画", "イギリス英語"),
    ("ドラマ", "アメリカ英語"),
    ("ドラマ", "イギリス英語"),
    ("YouTube", "アメリカ英語"),
    ("ニュース", "アメリカ英語"),
    ("ニュース", "イギリス英語"),
]


def _seed_categories(conn: sqlite3.Connection) -> None:
    rows: list[tuple[str, str, str]] = []
    for grp, names in CONVERSATION_SEED.items():
        rows += [("conversation", grp, n) for n in names]
    for grp, names in READING_SEED.items():
        rows += [("reading", grp, n) for n in names]
    for grp, names in WRITING_SEED.items():
        rows += [("writing", grp, n) for n in names]
    for grp, names in LITERATURE_SEED.items():
        rows += [("literature", grp, n) for n in names]
    conn.executemany(
        "INSERT OR IGNORE INTO categories (area, grp, name) VALUES (?, ?, ?)",
        rows,
    )


def _seed_listening(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO listening_topics (source, accent) "
        "VALUES (?, ?)",
        LISTENING_SEED,
    )


def _seed_words(conn: sqlite3.Connection) -> None:
    """Top-up: insert any seed word whose English isn't already present.
    De-duplicates against the DB AND within the combined list (case-insensitive)
    so the seed can grow over time without creating duplicate rows."""
    from .seed_data import WORDS
    from .seed_toeic import TOEIC_WORDS

    seen = {
        r["english"].lower()
        for r in conn.execute("SELECT english FROM words").fetchall()
    }
    new_rows = []
    for w in [*WORDS, *TOEIC_WORDS]:
        key = w[0].strip().lower()
        if key and key not in seen:
            seen.add(key)
            new_rows.append(w)
    if new_rows:
        conn.executemany(
            "INSERT INTO words (english, japanese, part_of_speech, example) "
            "VALUES (?, ?, ?, ?)",
            new_rows,
        )


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after the first release (idempotent)."""
    # 旧DBでも列の追加後に要約を取り込む。取り込み時刻(updated_at)を最終アクセスと混同しない。
    _add_col(conn, "suspicious_access_days", "last_seen", "last_seen TEXT")
    conn.execute("""
        INSERT OR IGNORE INTO logs.suspicious_access_days
            (ip, day, total, probe, authfail, ratelimited, errors4xx, last_seen)
        SELECT ip, date(last_seen, '+9 hours'), total, probe, authfail, ratelimited, errors4xx, last_seen
        FROM logs.suspicious_access WHERE exempt = 0
    """)
    # ver1.5.25までに取り込んだ行は last_seen が空。同じIP・同じ日(JST)の要約が30日以内に残っていれば
    # その最終時刻で埋める(空欄だけ・何度走っても同じ)。開始日の印は該当しないので空のまま=「時刻不明」。
    conn.execute("""
        UPDATE logs.suspicious_access_days
        SET last_seen = (SELECT s.last_seen FROM logs.suspicious_access s
                         WHERE s.ip = suspicious_access_days.ip AND s.exempt = 0
                           AND date(s.last_seen, '+9 hours') = suspicious_access_days.day)
        WHERE last_seen IS NULL AND EXISTS (
            SELECT 1 FROM logs.suspicious_access s
            WHERE s.ip = suspicious_access_days.ip AND s.exempt = 0
              AND date(s.last_seen, '+9 hours') = suspicious_access_days.day)
    """)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(words)")}
    if "level" not in cols:
        conn.execute("ALTER TABLE words ADD COLUMN level TEXT DEFAULT ''")
    if "domain" not in cols:
        conn.execute("ALTER TABLE words ADD COLUMN domain TEXT DEFAULT ''")
    if "detail" not in cols:  # 詳細情報(JSON)のキャッシュ
        conn.execute("ALTER TABLE words ADD COLUMN detail TEXT DEFAULT ''")
    pcols = {r["name"] for r in conn.execute("PRAGMA table_info(phrases)")}
    if "level" not in pcols:  # フレーズの難易度
        conn.execute("ALTER TABLE phrases ADD COLUMN level TEXT DEFAULT ''")
    if "detail" not in pcols:  # 詳細情報(JSON)のキャッシュ（フレーズ版）
        conn.execute("ALTER TABLE phrases ADD COLUMN detail TEXT DEFAULT ''")
    # 公開の用語集・フレーズ集(seo_pages)が毎回 分野/シーン別の集計と絞り込みを
    # 全件走査していた(2026-10-12独立照査MEDIUM-2: 語14,000件で1回30〜45ms)。
    # 列の追加(上の移行)より後に作る=古いDBでも失敗しない。ファイルはcontent側。
    conn.execute("CREATE INDEX IF NOT EXISTS content.idx_words_domain ON words(domain)")
    conn.execute("CREATE INDEX IF NOT EXISTS content.idx_phrases_scene ON phrases(scene)")
    mcols = {r["name"] for r in conn.execute("PRAGMA table_info(materials)")}
    if "mastery" not in mcols:
        conn.execute(
            "ALTER TABLE materials ADD COLUMN mastery INTEGER DEFAULT 0")
    scols = {r["name"] for r in conn.execute(
        "PRAGMA table_info(study_sessions)")}
    if "session_key" not in scols:  # 会話の自動記録を上書きするためのキー
        conn.execute(
            "ALTER TABLE study_sessions ADD COLUMN session_key "
            "TEXT DEFAULT ''")
    acols = {r["name"] for r in conn.execute(
        "PRAGMA table_info(audio_blobs)")}
    if "text_hash" not in acols:  # 番号↔テキストのズレ対策(2026-08-05)
        conn.execute(
            "ALTER TABLE audio_blobs ADD COLUMN text_hash "
            "TEXT DEFAULT ''")
    # 「完全に覚えた」フラグ(2026-08-18・忘却曲線から除外する用)。
    _add_col(conn, "user_word_progress", "perfect",
             "perfect INTEGER NOT NULL DEFAULT 0")
    _add_col(conn, "user_phrase_progress", "perfect",
             "perfect INTEGER NOT NULL DEFAULT 0")
    # チャージキーの無効化(2026-08-18・注文の再発行時に旧キーを失効させ、
    # 1注文につき常に「有効なキーは最大1本」にするため)。
    _add_col(conn, "charge_keys", "revoked_at", "revoked_at TEXT")
    # ログイン元IPのDNS逆引きホスト名(2026-08-20・管理画面のログイン
    # 履歴でアクセス元をざっくり把握するため)。
    _add_col(conn, "login_log", "hostname", "hostname TEXT DEFAULT ''")
    # テストユーザーフラグ(2026-08-20・管理画面の各種集計から開発用
    # テストアカウントを除外表示できるようにするため。管理者(role=admin)
    # ・メール未登録の招待ユーザーと合わせて3種類の独立したフィルタ軸)。
    _add_col(conn, "users", "is_test", "is_test INTEGER NOT NULL DEFAULT 0")
    # landing_visitsをページ閲覧に加えて登録試行も記録できるように拡張
    # (2026-08-20・管理画面「未登録アクセス状況」用)。
    _add_col(conn, "landing_visits", "kind",
             "kind TEXT NOT NULL DEFAULT 'visit'")
    _add_col(conn, "landing_visits", "success", "success INTEGER")
    # words.exampleを更新してもdetail.example_ja(訳)が古いまま残り、
    # 訳と例文が別内容になる事故が2026-08-05(3,303語)・2026-08-22
    # (2,452語)・2026-08-27(推定約3,500語)と3回繰り返し発生した
    # (毎回サブエージェント等で一括翻訳し直して手当てしていたが再発を
    # 防げていなかった)。表示側`app/routers/vocabulary.py`の
    # `_resolve_example_ja`は不一致を検知して非表示にする防御を既に
    # 持つが、DB側でも構造的に再発を防ぐため、exampleが変わったのに
    # detail.example_ja_srcが追随していない(=今後の書き込みが両方を
    # セットで更新するのを怠った)場合はexample_ja/example_ja_srcを
    # 自動的に消すトリガーを追加(2026-08-27)。同一UPDATE文で
    # detail側も正しく更新していれば発火しない(ローカルDBのコピーで
    # 動作確認済み)。
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS content.trg_words_example_ja_invalidate
        AFTER UPDATE OF example ON words
        FOR EACH ROW
        WHEN NEW.example IS NOT OLD.example
          AND json_valid(NEW.detail)
          AND (json_extract(NEW.detail, '$.example_ja_src') IS NULL
               OR json_extract(NEW.detail, '$.example_ja_src') != NEW.example)
        BEGIN
            UPDATE words
            SET detail = json_remove(detail, '$.example_ja', '$.example_ja_src')
            WHERE id = NEW.id;
        END;
    """)
    # 未ログイン訪問者を1人ずつ区別するための匿名セッションID
    # (2026-08-30・登録に至らない原因分析の常設化用。Cookie発行は
    # app/main.pyの_auth_contextミドルウェア、値の生成はapp/services/
    # auth.pyのGUEST_SID_COOKIE参照)。
    _add_col(conn, "landing_visits", "guest_sid", "guest_sid TEXT DEFAULT ''")
    _add_col(conn, "usage_events", "guest_sid", "guest_sid TEXT DEFAULT ''")
    # 登録試行の失敗理由を多角的に分析できるようにする(2026-09-07・
    # ユーザー要望「離脱しそうなところ様々なログ分析できるように」)。
    # kind='signup'の行にだけ意味を持つ: fail_reasonはapp/services/
    # errors.pyのエラーコード(成功時は空文字)、is_disposable_emailは
    # 使い捨てメールの既知ドメインだったか(成否を問わず記録。以前は
    # ブロックしていたが、正規利用者を弾く弊害の方が大きいと判断し
    # 許可制に変更、代わりにログでの可視化に切り替えた)。
    _add_col(conn, "landing_visits", "fail_reason",
             "fail_reason TEXT DEFAULT ''")
    _add_col(conn, "landing_visits", "is_disposable_email",
             "is_disposable_email INTEGER DEFAULT 0")
    # ブラウザのAccept-Languageヘッダー(2026-09-13・ユーザー要望「ブラウザ/
    # OSの言語設定を拾って集計に生かしたい」)。非日本語話者からのアクセス
    # 有無を確認する目的。過去分は遡って取得できないため空文字のまま。
    _add_col(conn, "landing_visits", "accept_language",
             "accept_language TEXT DEFAULT ''")
    # paypay_actionsは元々admin専用テストツールの監査ログだったが、
    # 実課金導線(paypay_charge.py)の追加でユーザー本人の操作も記録する
    # ようになったため、admin_user_idとは別にuser_idを追加(2026-09-01)。
    _add_col(conn, "paypay_actions", "user_id",
             "user_id INTEGER REFERENCES users(id)")
    # 返金してもpt残高が自動で取り消されない抜け穴の修正
    # (2026-09-02・claude-fable-5レビュー指摘)。credited_atと対になる
    # 列で、付与済みのptを取り消し済みかどうかを原子的に判定する用途
    # (app/services/paypay.pyのreverse_credit_if_refunded参照)。
    _add_col(conn, "paypay_payments", "refunded_at", "refunded_at TEXT")
    # クリューモード別の最終スコア倍率(2026-09-05ユーザー指示で、当初の
    # 「ヒント使用ごとに減点」方式から差し替え。既存セッションはDEFAULT
    # 1.0=等倍を引き継ぐ。旧hint_pct列は未使用のまま残るが実害はない)。
    _add_col(conn, "crossword_sessions", "score_multiplier",
             "score_multiplier REAL NOT NULL DEFAULT 1.0")
    # 「最初から」(/restart)・保存(ピン留め)機能(2026-09-05)。
    _add_col(conn, "crossword_sessions", "word_count",
             "word_count INTEGER NOT NULL DEFAULT 10")
    _add_col(conn, "crossword_sessions", "english_style",
             "english_style TEXT NOT NULL DEFAULT 'fill_blank'")
    _add_col(conn, "crossword_sessions", "japanese_style",
             "japanese_style TEXT NOT NULL DEFAULT 'simple'")
    _add_col(conn, "crossword_sessions", "level_min", "level_min TEXT")
    _add_col(conn, "crossword_sessions", "level_max", "level_max TEXT")
    _add_col(conn, "crossword_sessions", "pinned",
             "pinned INTEGER NOT NULL DEFAULT 0")
    _add_col(conn, "crossword_sessions", "compact",
             "compact INTEGER NOT NULL DEFAULT 0")
    # 不正解時の部分一致開示の甘さ(2026-09-05ユーザー要望「難易度低なら
    # 50%一致で開示」)。既存セッションはDEFAULT 'normal'=旧来の一律0.8
    # 挙動を引き継ぐ。
    _add_col(conn, "crossword_sessions", "answer_difficulty",
             "answer_difficulty TEXT NOT NULL DEFAULT 'normal'")
    # サンプルクロスワードのゲスト個別区別用(2026-09-05・上記CREATE TABLE
    # のコメント参照)。
    _add_col(conn, "crossword_sessions", "guest_sid",
             "guest_sid TEXT NOT NULL DEFAULT ''")
    # サンプルの公開階層(2026-09-05ユーザー指示「未登録でも一覧は見えるが
    # プレイは登録者限定、にできるサンプルを作りたい」)。is_activeは
    # 「一覧にすら出さない(未解放)」を表すので、それとは別に「一覧には
    # 出すがゲストはプレイ不可(登録者限定)」を区別する列を追加する。
    # 既定0=登録者限定側(安全側のデフォルト)、個別に1へ更新したものだけ
    # ゲストもプレイ可(解放)にする。
    _add_col(conn, "crossword_samples", "guest_playable",
             "guest_playable INTEGER NOT NULL DEFAULT 0")
    # サンプルのタイトル/説明/タグの多言語訳(2026-09-26・オーナー要望「題名
    # くらいは多言語化したい」)。加算的なNULL許容列で、既存のtitle/description/
    # domains(日本語)には一切触れない。中身は
    # {"en": {"title": "...", "description": "...", "tags": ["...", ...]},
    #  "zh-CN": {...}, "zh-TW": {...}}のJSON。tagsはdomains(カンマ区切り)と
    # 同じ順序・同じ個数。NULL/その言語の訳が無い場合は日本語のまま表示する
    # (games.py _localize_sample参照)。投入はscripts/set_crossword_sample_
    # translations.py(タイトル一致で対象行だけを更新)。
    _add_col(conn, "crossword_samples", "i18n_json", "i18n_json TEXT")
    # 大分類まるごと/全分野でのクロスワード作成に対応(2026-09-06・
    # 上のCREATE TABLE crossword_sessionsのコメント参照)。
    _add_col(conn, "crossword_sessions", "category",
             "category TEXT NOT NULL DEFAULT ''")
    # 画面サイズを考慮した盤面形状モード(2026-09-06・「compact」とは
    # 独立した詰め方の選択肢。games.py NewGamePayload.screen_fit参照)。
    _add_col(conn, "crossword_sessions", "screen_fit",
             "screen_fit INTEGER NOT NULL DEFAULT 0")
    _migrate_analytics_2026_09_19(conn)
    _migrate_admin_memo_status_2026_09_20(conn)
    _migrate_multiuser(conn)
    # アクセスログの地理的可視化(管理画面の地図表示・2026-09-29〜)用。
    # ipapi.co/ipwho.isは元々緯度経度もJSONに含めて返しているが今まで
    # 保存していなかった列を追加(新規の外部問い合わせは増えない)。
    _add_col(conn, "ip_geo_cache", "latitude", "latitude REAL")
    _add_col(conn, "ip_geo_cache", "longitude", "longitude REAL")


def _migrate_admin_memo_status_2026_09_20(conn: sqlite3.Connection) -> None:
    """メモ（管）の状態を5種類(起票/対応済み/対応不要/ペンディング/
    クローズ)にした際の移行。旧「未対応」は「起票」に読み替える。冪等
    (該当行が無ければ何もしない)。既存テーブルのDEFAULT '未対応'は
    SQLiteでは変えられないため、アプリ側が`status`を必ず明示して挿入する
    (admin_memos.create_memo)。resolved_atは変えない。"""
    conn.execute(
        "UPDATE admin_memos SET status = '起票' WHERE status = '未対応'")


def _migrate_analytics_2026_09_19(conn: sqlite3.Connection) -> None:
    """ユーザー行動・成長のための計測設計フェーズ1(2026-09-19)で足す
    列とインデックス。すべて冪等（_add_col / CREATE INDEX IF NOT EXISTS）。
    既存行は列のDEFAULT(0/空文字)扱い＝旧データはis_internal=0・
    bot_mark=0(未判定)・流入元なしとして読める。

    - 3-D 自分とボットの除外: landing_visits/usage_events/client_errors
      に is_internal(内部Cookie由来=自分の端末)、landing_visits に
      bot_mark(visitor_kind.classify_uaの記録時の結果・0=印なし)。
    - 3-A 流入元の帰属: landing_visits に referrer_host(ホスト名のみ)・
      utm_*(許可キーのみ64字)・has_gclid(gclid/gbraid/wbraidの有無だけ・
      値は保存しない)・landing_path。
    - 3-B JS到達ビーコン: usage_events に value(ms等の数値)。
    - 3-M guest_sid↔user_idの明示保存: users.signup_guest_sid、
      landing_visits.user_id(kind='signup'かつ成功行のみ)、
      login_log.guest_sid。
    - 3-K インデックス: guest_sid起点のファネル系クエリ・期間絞り用。
      (IPは360日経過後にHMACハッシュ化する→2026-09-21に実装済み:
      services/ip_retention.py・毎日のscripts/prune_usage_events.pyから実行。
      usage_eventsの保持は90日で確定。)
    """
    for col, ddl in (
        ("referrer_host", "referrer_host TEXT DEFAULT ''"),
        ("utm_source", "utm_source TEXT DEFAULT ''"),
        ("utm_medium", "utm_medium TEXT DEFAULT ''"),
        ("utm_campaign", "utm_campaign TEXT DEFAULT ''"),
        ("utm_content", "utm_content TEXT DEFAULT ''"),
        ("has_gclid", "has_gclid INTEGER DEFAULT 0"),
        ("landing_path", "landing_path TEXT DEFAULT ''"),
        ("bot_mark", "bot_mark INTEGER DEFAULT 0"),
        ("is_internal", "is_internal INTEGER DEFAULT 0"),
        ("user_id", "user_id INTEGER"),
    ):
        _add_col(conn, "landing_visits", col, ddl)
    _add_col(conn, "usage_events", "value", "value REAL")
    _add_col(conn, "usage_events", "is_internal",
             "is_internal INTEGER DEFAULT 0")
    _add_col(conn, "client_errors", "is_internal",
             "is_internal INTEGER DEFAULT 0")
    # guest_sid列は作成時からCREATE TABLEにあるが、下のindexが列の存在を
    # 前提にするため念のため冪等に確認する(旧スキーマ由来のDB対策)。
    _add_col(conn, "client_errors", "guest_sid", "guest_sid TEXT DEFAULT ''")
    _add_col(conn, "login_log", "guest_sid", "guest_sid TEXT DEFAULT ''")
    _add_col(conn, "users", "signup_guest_sid",
             "signup_guest_sid TEXT DEFAULT ''")
    # d6fd123(ver1.5.12の初版)で作られたDB向け: 使用時のIPの変換値の列(後から追加した・再照査N-7)
    _add_col(conn, "password_reset_tokens", "used_ip_hash",
             "used_ip_hash TEXT NOT NULL DEFAULT ''")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS logs.idx_usage_events_guest "
        "ON usage_events(guest_sid, created_at)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS logs.idx_landing_visits_guest "
        "ON landing_visits(guest_sid)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS logs.idx_landing_visits_created "
        "ON landing_visits(created_at)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS logs.idx_client_errors_guest "
        "ON client_errors(guest_sid)")


def _add_col(conn: sqlite3.Connection, table: str, col: str,
             ddl: str) -> None:
    """Add a column if it does not yet exist (idempotent)."""
    have = {r["name"] for r in conn.execute(
        f"PRAGMA table_info({table})")}
    if col not in have:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


# owner(=ローカル単一ユーザー)の固定 id。MULTIUSER=0 はこの user で動く。
OWNER_USER_ID = 1


def _migrate_multiuser(conn: sqlite3.Connection) -> None:
    """§A: user_id 列の付与 / owner 作成 / 既存進捗の per-user 移行。
    すべて冪等（何度呼んでも安全）。"""
    # 1) 既存テーブルに user_id を付与（既定 owner=1）。
    for tbl in ("ai_usage", "word_attempts", "phrase_attempts",
                "study_sessions", "conversation_log", "deck_progress"):
        _add_col(conn, tbl, "user_id",
                 "user_id INTEGER NOT NULL DEFAULT 1")
    # users に allow_banned（§E・既定0=禁止用語不可）を後付け。
    _add_col(conn, "users", "allow_banned",
             "allow_banned INTEGER NOT NULL DEFAULT 0")
    # decks を per-user に（既存は owner=1）。
    _add_col(conn, "decks", "user_id",
             "user_id INTEGER NOT NULL DEFAULT 1")
    # ai_usage に ip を付与（既定空文字＝アカウント共有の異常検知用・E2）。
    _add_col(conn, "ai_usage", "ip", "ip TEXT DEFAULT ''")
    # users に session_epoch を付与（既定0＝セッション個別無効化用・B4）。
    # ログインCookieにこの世代番号を埋め込み、DB側の現在値と食い違えば
    # 無効なセッションとして扱う。値を+1すると、そのユーザーの既存の
    # 全セッションだけを一括で強制ログアウトできる。
    _add_col(conn, "users", "session_epoch",
             "session_epoch INTEGER NOT NULL DEFAULT 0")
    # 登録画面拡充（2026-08-13・ユーザー指示）: 氏名/フリガナ(必須項目)＋
    # 任意アンケート(職業/年代/性別/目的/流入経路/自由記入欄)。
    # survey_occupation_category/detail・survey_interest_areasは同日中に
    # 職業の大分類→小分類(複数チェック)＋興味のある分野(複数チェック)へ
    # 拡張した際の追加列（旧survey_occupationは新フォームでは未使用だが
    # 列自体は互換のため残す）。
    for col in ("full_name", "furigana", "survey_occupation",
                "survey_occupation_category", "survey_occupation_detail",
                "survey_age_group", "survey_gender", "survey_purpose",
                "survey_referral", "survey_free_text",
                "survey_interest_areas"):
        _add_col(conn, "users", col, f"{col} TEXT DEFAULT ''")
    # 2026-08-22: 必須項目を「氏名(本名)」から「呼んでほしいお名前」(仮名・
    # ニックネーム可、チャージキー発行等の連絡時の宛名に使う)へ入れ替え。
    # 名前自体は display_name 列(既存)を再利用し、読み方だけこの列に追加。
    _add_col(conn, "users", "display_name_furigana",
             "display_name_furigana TEXT DEFAULT ''")
    _migrate_membership_status(conn)
    _migrate_public_samples(conn)


def _migrate_public_samples(conn: sqlite3.Connection) -> None:
    """未ログインでも安全に見せられる「サンプル教材」の印(2026-08-12)。
    `materials`は本来ログイン必須(実際の生成物を含みうる)だが、意図的に
    作成したサンプル(area='reading'/'listening'/'writing_sample'/
    'conversation_sample')だけは`GET /api/learn/samples`
    (`app/routers/learn.py`)経由でゲストにも公開する。area単体では
    reading/listeningの実データと区別できないため、この列で明示的に
    印を付ける。"""
    have_col = "is_public_sample" in {
        r["name"] for r in conn.execute("PRAGMA table_info(materials)")}
    _add_col(conn, "materials", "is_public_sample",
             "is_public_sample INTEGER NOT NULL DEFAULT 0")
    if not have_col:
        # 2026-08-12に作成した40件のサンプルは、タイトルに共通の
        # 「・サンプル)」マーカーが入っている（生成時の命名規則）。
        # 列を新規追加したこの瞬間の一回限りでバックフィルする
        # (Wチェック監査(fable)で指摘・2026-08-12修正: 以前は毎起動で
        # このUPDATEが走り続けており、field/destination等の自由入力欄
        # (`app/routers/learn.py`の`generate`/`trip_prep`)にユーザーが
        # 偶然/意図的に同じ文字列を含めると、次回起動時に**自分の生成物
        # が全ユーザー・未ログインゲストにまで公開されてしまう**穴が
        # あった。今後この文字列一致による自動公開は二度と走らない)。
        conn.execute(
            "UPDATE materials SET is_public_sample = 1 "
            "WHERE is_public_sample = 0 AND title LIKE '%・サンプル)%'"
        )
    # セキュリティ修正(2026-08-12・第2回監査で発見): materialsに所有者が
    # 無く、/api/learn/materials系が全ユーザーの生成物(出張準備で貼り付けた
    # 自社資料等の機密を含みうる)を無差別に返していた重大な情報漏えい。
    # user_idを追加しread側で絞り込む(app/routers/learn.py参照)。
    # 既存行(所有者不明)はis_public_sample=1のもの以外、暫定でオーナー
    # (id=1)に帰属させる(このバグの発生当時は実質オーナー本人の生成物が
    # 大半だったため。以後の生成は都度current_user_id()を記録する)。
    _add_col(conn, "materials", "user_id", "user_id INTEGER")
    conn.execute(
        "UPDATE materials SET user_id = ? "
        "WHERE user_id IS NULL AND is_public_sample = 0",
        (OWNER_USER_ID,),
    )


def _migrate_membership_status(conn: sqlite3.Connection) -> None:
    """会員ステータス（ゴールド/シルバー/ブロンズ等）の土台(2026-08-12)。
    称号の判定条件・pt割引率・達成時のpt付与ロジックは今後検討・未実装。
    ここでは値を保持するための列だけを用意する（拡張の余地を残す目的）。
    会員登録年月日は既存の`users.created_at`を流用し、学習数は
    `word_attempts`/`phrase_attempts`等から算出可能なため、ここでは
    重複して持たない。"""
    _add_col(conn, "users", "membership_tier",
             "membership_tier TEXT NOT NULL DEFAULT 'bronze'")
    _add_col(conn, "users", "membership_tier_since",
             "membership_tier_since TEXT")
    _add_col(conn, "users", "membership_tier_change_count",
             "membership_tier_change_count INTEGER NOT NULL DEFAULT 0")
    # ゴールド/シルバー/ブロンズとは別軸の称号用リザーブ（用途未定）。
    _add_col(conn, "users", "membership_title_reserve",
             "membership_title_reserve TEXT")
    # 利用時間の累計（秒）。集計ロジック(セッション計測等)は未実装で常に0。
    _add_col(conn, "users", "usage_seconds_total",
             "usage_seconds_total INTEGER NOT NULL DEFAULT 0")
    # 汎用リザーブ（用途未定・将来の項目追加用）。
    _add_col(conn, "users", "status_reserve_1", "status_reserve_1 TEXT")
    _add_col(conn, "users", "status_reserve_2", "status_reserve_2 TEXT")

    # 2) owner ユーザーを用意（無ければ作成。パスワードは admin.py で設定）。
    n = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if n == 0:
        from .config import settings
        owner = (settings.nickname or "owner").strip() or "owner"
        conn.execute(
            "INSERT INTO users (id, username, role, display_name) "
            "VALUES (?, ?, 'admin', ?)",
            (OWNER_USER_ID, owner, owner),
        )

    # 3) 既存の words/phrases 進捗を owner の per-user テーブルへ初期移行。
    #    PK 衝突は無視（=一度だけ実行され、以後は上書きしない）。進捗のある
    #    行だけ移す（未学習は accessor 側で既定0 として扱う）。
    conn.execute(
        "INSERT OR IGNORE INTO user_word_progress "
        "(user_id, word_id, mastery, last_studied, times_asked, "
        " times_correct, ask_en2ja, ok_en2ja, ask_ja2en, ok_ja2en, "
        " review_level, next_review) "
        "SELECT ?, id, mastery, last_studied, times_asked, times_correct, "
        " ask_en2ja, ok_en2ja, ask_ja2en, ok_ja2en, review_level, "
        " next_review FROM words "
        "WHERE mastery > 0 OR times_asked > 0 OR review_level > 0",
        (OWNER_USER_ID,),
    )
    conn.execute(
        "INSERT OR IGNORE INTO user_phrase_progress "
        "(user_id, phrase_id, mastery, last_studied, study_count, "
        " times_asked, times_correct, ask_en2ja, ok_en2ja, ask_ja2en, "
        " ok_ja2en, review_level, next_review) "
        "SELECT ?, id, mastery, last_studied, study_count, times_asked, "
        " times_correct, ask_en2ja, ok_en2ja, ask_ja2en, ok_ja2en, "
        " review_level, next_review FROM phrases "
        "WHERE mastery > 0 OR times_asked > 0 OR review_level > 0",
        (OWNER_USER_ID,),
    )


def _check_no_duplicate_table_names(conn: sqlite3.Connection) -> None:
    """2026-09-14 DB分割ガード: main(core)/content/logsの3スキーマに
    同名テーブルが無いことを起動時に確認する。SQLiteは同名テーブルが
    複数ATTACH先に存在してもエラーにせず未修飾参照が片方だけを指す
    ようになる(=もう片方は静かに参照不能になる)ため、移行ミスを即座に
    検知できるようこの一回限りのチェックを設ける（サブエージェントによる
    技術検証で判明した注意点、docs/TODO.md「DB分割の検討」参照）。"""
    # sqlite_sequence はAUTOINCREMENT用のSQLite内部テーブルで、
    # ファイルごとに1つずつ存在するのが正常(重複ではない)ため除外する。
    rows = conn.execute(
        "SELECT name, 'main' AS db FROM sqlite_master "
        "WHERE type='table' AND name != 'sqlite_sequence' "
        "UNION ALL "
        "SELECT name, 'content' FROM content.sqlite_master "
        "WHERE type='table' AND name != 'sqlite_sequence' "
        "UNION ALL "
        "SELECT name, 'logs' FROM logs.sqlite_master "
        "WHERE type='table' AND name != 'sqlite_sequence'"
    ).fetchall()
    seen: dict[str, str] = {}
    dupes = []
    for r in rows:
        name, dbname = r["name"], r["db"]
        if name in seen and seen[name] != dbname:
            dupes.append((name, seen[name], dbname))
        else:
            seen[name] = dbname
    if dupes:
        detail = ", ".join(f"{n}({a}/{b})" for n, a, b in dupes)
        raise RuntimeError(
            f"DB分割ガード: 同名テーブルが複数DBに存在します: {detail}"
        )


def _guard_against_premature_split_startup() -> None:
    """2026-09-14 DB分割ガード(Fable指摘C3、2回目レビューM-3で部分状態も
    追加): 新スキーマ対応コードがデプロイされたのに移行スクリプト
    (scripts/migrate_split_db_2026_09_14.py)がまだ実行されていない場合、
    `get_connection()`が(sqlite3.connect()の仕様により)黙って空の
    core.db/content.db/logs.dbを新規作成してしまい、ヘルスチェックは
    DBの中身を見ないため「全ユーザー・決済履歴が消えた状態」がそのまま
    健全起動と判定されてしまう(9/13事故と同種の危険)。
    さらに、3ファイルの一部だけが存在する「中途半端な状態」(例:
    core.dbはあるがcontent.db/logs.dbが無い)も同様に危険と判明した
    (2回目Fableレビュー実機テスト: この状態で起動すると、無いcontent.db
    に対して`_seed_words`が既定のシード単語(399語)を黙って新規作成し、
    既存ユーザーの学習記録(user_word_progress等)が本来指していた語とは
    別の語を指してしまう=進捗が入れ替わって見える)。したがって、
    3ファイルは「揃って存在」か「1つも無い(真の新規環境)」のどちらか
    以外は拒否する。旧`vocabulary.db`が存在するのに3ファイルが揃って
    いない場合も同様に拒否する。いずれも明示的に`ALLOW_FRESH_DB=1`が
    設定されていない限り拒否する(sqlite3.connect()を一切呼ぶ前に、
    ファイル存在チェックだけで判定する必要がある点に注意)。"""
    if os.getenv("ALLOW_FRESH_DB") == "1":
        return
    legacy_db = paths.data_dir / "vocabulary.db"
    split_files = [paths.db_file, paths.content_db_file, paths.logs_db_file]
    existing_split = [p for p in split_files if p.exists()]

    if 0 < len(existing_split) < len(split_files):
        missing = [p for p in split_files if not p.exists()]
        raise RuntimeError(
            "起動を拒否しました: DB分割の3ファイルの一部だけが存在します"
            f"(存在: {existing_split} / 不在: {missing})。中途半端な状態"
            "での起動は、無いファイル側が黙って空スキーマで新規作成され、"
            "既存ユーザーの学習記録が別の語を指してしまう等の重大な不整合"
            "を招きます。移行のやり直しか手動復旧が必要です。本当に新規"
            "環境として始めたい場合のみ環境変数 ALLOW_FRESH_DB=1 を"
            "設定してください。"
        )

    if legacy_db.exists() and not existing_split:
        raise RuntimeError(
            f"起動を拒否しました: {legacy_db} は存在しますが "
            f"{paths.db_file} がありません。DB分割の移行スクリプトが "
            "まだ実行されていない可能性があります(移行スクリプトを先に"
            "実行してください)。本当に新規環境として空DBから始めたい"
            "場合のみ環境変数 ALLOW_FRESH_DB=1 を設定してください。"
        )


def init_db() -> None:
    """Create the schema and seed reference data. Safe to call repeatedly."""
    paths.ensure()
    _guard_against_premature_split_startup()
    with db() as conn:
        conn.executescript(SCHEMA)
        _check_no_duplicate_table_names(conn)
        _migrate(conn)
        _seed_categories(conn)
        _seed_listening(conn)
        _seed_words(conn)
        _seed_phrases(conn)
        # Record install date for monthly-decay bookkeeping.
        conn.execute(
            "INSERT OR IGNORE INTO app_state (key, value) VALUES "
            "('last_decay_month', ?)",
            (date.today().strftime("%Y-%m"),),
        )
