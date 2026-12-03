// getBackendState() の最小テスト。
//
// backend.ts は Tauri 依存の import を持つが、vitest（node 環境）でも import 自体は
// 通る（`@tauri-apps/*` への import は dynamic import か型のみなので、モジュール読み込み
// 時点では評価されない）。ただし状態を書き換える `tick()`/`setState` は非公開で、
// `startBackendWatch()` も `isTauri()` が false（このテスト環境）だと何もしないため、
// down への遷移を外から駆動して検証することはできない — できるのは「モジュール初期値を
// 正しく読めること」の確認まで。down への遷移は backendState.test.ts の純粋関数テストが
// 別途カバーしている。
import { test, assert } from 'vitest'
import { ALREADY_RUNNING_CODE, bannerView, getBackendState, isAlreadyRunning, restartFailureKey } from './backend'
import ja from '../i18n/locales/ja/settings.json'
import en from '../i18n/locales/en/settings.json'

test('getBackendState はモジュールの現在値を返す（初期値は ok）', () => {
  assert.equal(getBackendState(), 'ok')
})

test('殻が already_running を返したときだけ、別の文の鍵を選ぶ', () => {
  // 殻（desktop/src-tauri の ALREADY_RUNNING_CODE）と同じ文字列。どちらかだけ変えると、画面が別の文に落ちる
  assert.equal(ALREADY_RUNNING_CODE, 'already_running')
  // Tauri の Err は文字列で届く
  assert.equal(restartFailureKey(ALREADY_RUNNING_CODE), 'backendDown.alreadyRunning')
  assert.equal(restartFailureKey(`${ALREADY_RUNNING_CODE}\n`), 'backendDown.alreadyRunning')
  assert.equal(restartFailureKey(new Error(ALREADY_RUNNING_CODE)), 'backendDown.alreadyRunning')
  // ほかの失敗は、いつもの文
  assert.equal(restartFailureKey('port 8765 is held by another program'), 'backendDown.restartFailed')
  assert.equal(restartFailureKey('no backend runtime found'), 'backendDown.restartFailed')
  assert.equal(restartFailureKey(new Error('boom')), 'backendDown.restartFailed')
  assert.equal(isAlreadyRunning('not already_running at all'), false)
})

test('「すでに動いています」の文（ja／en）は決めた文のまま・内部の名前を使わない', () => {
  assert.equal(
    ja.backendDown.alreadyRunning,
    'アプリがすでに動いています。開いている Asterism を終了してから、もう一度開いてください。',
  )
  assert.equal(
    en.backendDown.alreadyRunning,
    'Asterism is already running. Quit the running Asterism, then open it again.',
  )
  for (const text of [ja.backendDown.alreadyRunning, en.backendDown.alreadyRunning]) {
    assert.notMatch(text, /lock|flock|PID|asterism-api|ロック|印|バックエンド|backend/i)
  }
})

test('「すでに動いている」と分かったあとは、文を入れ替え、再起動のボタンを出さない', () => {
  // 押しても直らないのに「再起動すれば直ります」と出し続けない（1 つの文だけを出す）
  assert.deepEqual(bannerView({ key: 'backendDown.alreadyRunning' }), {
    messageKey: 'backendDown.alreadyRunning',
    showRestart: false,
    errorKey: null,
  })
  // ふつうの失敗と、まだ押していないときは、今までどおり（文・ボタン・失敗の文）
  assert.deepEqual(bannerView({ key: 'backendDown.restartFailed' }), {
    messageKey: 'backendDown.message',
    showRestart: true,
    errorKey: 'backendDown.restartFailed',
  })
  assert.deepEqual(bannerView(null), { messageKey: 'backendDown.message', showRestart: true, errorKey: null })
})
