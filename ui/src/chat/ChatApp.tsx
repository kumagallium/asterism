// 殻（PR 14d-1・design.md §23.11）: 左＝ナビ 3 つ（取り込み・知識グラフ・チャット）／中央／右の 3 領域。
// 場所ごとに中央と右の中身を並べ替えるだけで、状態（今のチャット・選んだ点・図の読み取り）は場所をまたいで 1 つ。
// hash が唯一の真実源（`#/import`・`#/graph`・`#/chat`・`#/chat/<id>`・`#/settings`。`#/` は最初に開く場所に置き換える）。
// `navigate()` が pushState/replaceState で hash を書き、hashchange（戻る・進む・手入力）でも state に反映する。
// 話の状態（手番・題・テーマ・未確認の下書き）はサーバが持つ。ここは取得・状態・DOM だけで、変換は chatState.ts の純関数。
import { allDocumentNames } from './sourcePickerUtil'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { BrandMark, BrandWordmark, GearIcon, MenuIcon } from '../icons'
import { subscribeJob, type JobHandle } from '../api'
import { getServerSetting } from '../appSettings'
import { useLlmSettings } from '../settings/context'
import { ThemesApiError } from '../themes/themesApi'
import {
  confirmTurn,
  createSession,
  deleteSession,
  getPoint,
  getSession,
  isAiUnset,
  postAttachFromSource,
  isKeyMissing,
  listSessions,
  postAttach,
  postImportTable,
  postTurn,
  revertTurn,
  type BindingDecision,
  type ConfirmOnly,
  type GraphOp,
  type Point,
  RevertFailedError,
  type Undone,
  type SetAnswerBody,
  type Session,
  type SessionSummary,
  type SkyDraft,
  type ScopeBody,
  type TurnInput,
} from './chatApi'
import { chatHash, legacyHashRewrite, parseChatHash, placeOf, placeRouteOf, sameView, type ChatRoute, type ChatView, type Place } from './chatRoute'
import { firstPlace, readLastPlace, writeLastPlace } from './firstPlace'
import { pointQueryOf, removeOf, sameSel, thinPointOf, type Highlight, type PointSel } from './chatState'
import { applyConfirm, applyRevert, applyTurnResponse, handFormShown, nameTable, nextHandKey, preferReloaded, runningJobs } from './chatState'
import { AddPanel } from './AddPanel'
import { ChatPane } from './ChatPane'
import { HandForm } from './HandForm'
import { ContentsPanel } from './ContentsPanel'
import { SentencesPanel } from './SentencesPanel'
import { ScopeBar } from './ScopeBar'
import { pointGroupOf, readSubTab, rowsOfDraft, rowsOfPoint, shrinkScope, subTabOf, writeSubTab, type SentenceRow, type SubTab, type SubTabChoice } from './sentenceRows'
import type { SkyQuestion } from '../sky/skyApi'
import { QuestionsPanel } from './QuestionsPanel'
import { normalizeQuestion, questionsForTab } from './questionsState'
import { contentsKeyOf } from './contentsKey'
import { useContents } from './useContents'
import { MapView as MapHost } from './map/MapView'
import { useSky } from './useSky'
import { draftNodeId, kindId, termId } from '../sky/skyLayout'
import { SessionList } from './SessionList'
import { NavRail } from './NavRail'
import { PlaceTabbar } from './PlaceTabbar'
import { ImportPlace } from './ImportPlace'
import { PointCard } from './PointCard'
import { PaperReader } from './PaperReader'
import { GraphFilters, GraphPlaceSide, MapLegend } from './graphPlace/GraphPlace'
import { ledgerNodeId, parseLedgerNode, withoutCopyDatasets } from './graphPlace/ledgerDrafts'
import { placedIndex, placedIriOf, withTermRoles } from './graphPlace/placedTerms'
import { useStoreRoles } from './graphPlace/useStoreRoles'
import { filterStoreSky } from './graphPlace/storeFilter'
import { datasetsShown, hasWords, isDatasetNode, withoutDatasetSide } from './graphPlace/datasetVisibility'
import { useLedgers } from './graphPlace/useLedgers'
import { useLedgerQuestions } from './ledgerAnswer/ledgerQuestionsApi'
import { LEDGER_CHANGED_EVENT, LEDGER_REVIEWED_EVENT } from './ledgerAnswer/review'
import { ReaderSlot } from './ReaderSlot'
import { PaperReaderContext, type PaperReaderApi } from './paperReaderContext'
import { useChatLayout } from './useChatLayout'
import './chat.css'

type Busy = 'send' | 'confirm' | 'revert' | null

/** いまの hash を読む。旧い hash は新しい場所へ、壊れた id・余計なパスは正しい形へ置き換える（`#/` は後で最初に開く場所に置き換わる）。 */
function readHash(): ChatRoute {
  const next = legacyHashRewrite(window.location.hash)
  if (next) window.history.replaceState(null, '', next)
  const r = parseChatHash(window.location.hash)
  if (r.kind !== 'root' && chatHash(r) !== window.location.hash) window.history.replaceState(null, '', chatHash(r))
  return r
}

const messageOf = (e: unknown): string => (e instanceof Error ? e.message : String(e))

/** 知識グラフを入れ物いっぱいに出すときに引く高さ（見出し・凡例・上下の余白）。 */
const MAP_CHROME_PX = 96
/** 「チャット」の右で知識グラフが取る高さの割合。下に 1 枚と「関係」「データ」「問い」が続くので半分弱。 */
const CHAT_MAP_RATIO = 0.45
/** 「知識グラフ」の場所で、図の上に積む絞り込みの分（図の高さから引く）。 */
const GRAPH_FILTERS_PX = 110

export function ChatApp() {
  const { t, i18n } = useTranslation('chat')
  const { t: ts } = useTranslation('settings')
  const { t: tsky } = useTranslation('sky')
  const { t: tq } = useTranslation('questions')
  const { t: tb } = useTranslation()
  const lang: 'ja' | 'en' = i18n.language.startsWith('en') ? 'en' : 'ja'
  const { openSettings, settingsOpen, getActiveCredentials, isReady } = useLlmSettings()
  const layout = useChatLayout()

  // ── ルート ──
  const [route, setRoute] = useState<ChatRoute>(readHash)
  // 今のチャット。ほかの場所に居るあいだも持つ（左の「チャット」で戻る先・手番の入り先）
  const [view, setView] = useState<ChatView>(() => {
    if (route.kind === 'new' || route.kind === 'session') return route
    const chat = readLastPlace()?.chat
    return chat ? { kind: 'session', id: chat } : { kind: 'new' }
  })
  // 今の場所。設定は上に重なるだけなので、開く前の場所のまま。`#/` が決まるまでは null
  const [place, setPlace] = useState<Place | null>(() => placeOf(route))
  // 取り込みの中央に、かんたん（AI 未設定のときの決定論のフォーム）を出しているか
  const [importAdd, setImportAdd] = useState(() => route.kind === 'import' && !!route.add)
  const show = useCallback((r: ChatRoute) => {
    setRoute(r)
    // 同じチャットなら前の値のまま（戻る・進むのたびに作り直すと、開いている論文が閉じる）
    if (r.kind === 'new' || r.kind === 'session') setView((cur) => (sameView(cur, r) ? cur : r))
    if (r.kind === 'import') setImportAdd(!!r.add)
    const p = placeOf(r)
    if (p) setPlace(p)
  }, [])
  const navigate = useCallback(
    (r: ChatRoute, opts?: { replace?: boolean }) => {
      const h = chatHash(r)
      if (window.location.hash !== h) {
        if (opts?.replace) window.history.replaceState(null, '', h)
        else window.history.pushState(null, '', h)
      }
      show(r)
    },
    [show],
  )
  useEffect(() => {
    const onHash = () => show(readHash())
    window.addEventListener('hashchange', onHash)
    return () => window.removeEventListener('hashchange', onHash)
  }, [show])
  /** 今の場所のルート（設定を閉じたときに戻る先）。 */
  const placeRoute = useCallback((): ChatRoute => placeRouteOf(place, view, importAdd), [place, view, importAdd])
  // 手番を生む操作は「チャット」に移って続ける（契約 §1 ⑤）。最新の場所と今のチャットを ref で読む
  const placeRef = useRef(place)
  const viewRef = useRef(view)
  useEffect(() => {
    placeRef.current = place
    viewRef.current = view
  }, [place, view])
  const toChat = useCallback(() => {
    if (placeRef.current !== 'chat') navigate(viewRef.current)
  }, [navigate])

  // #/settings: モーダルを開き、閉じたら元の場所へ戻す
  const armed = useRef(false)
  useEffect(() => {
    if (route.kind === 'settings') openSettings()
    else armed.current = false
    // openSettings は毎回作り直されるので、ルートの変化だけで回す
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [route.kind])
  useEffect(() => {
    if (route.kind !== 'settings') return
    if (settingsOpen) armed.current = true
    else if (armed.current) navigate(placeRoute(), { replace: true })
  }, [route.kind, settingsOpen, placeRoute, navigate])

  // 最後に居た場所を覚える（次に `#/` で開いたときの行き先）
  useEffect(() => {
    if (!place || route.kind === 'root' || route.kind === 'settings') return
    writeLastPlace(view.kind === 'session' ? { place, chat: view.id } : { place })
  }, [place, view, route.kind])

  // ── 話の一覧 ──
  const [sessions, setSessions] = useState<SessionSummary[] | null>(null)
  const [listError, setListError] = useState<Error | null>(null)
  const reloadSessions = useCallback(() => {
    listSessions()
      .then((s) => {
        setSessions(s)
        setListError(null)
      })
      .catch((e: unknown) => setListError(e instanceof Error ? e : new Error(String(e))))
  }, [])
  useEffect(() => {
    reloadSessions()
  }, [reloadSessions])

  // ── 開いている話 ──
  // 話は「どの id のものか」と一緒に持つ（別の話へ移った瞬間に古い中身が出ない・effect で state を捨てない）
  const [loaded, setLoaded] = useState<{ id: string; session: Session } | null>(null)
  const [failed, setFailed] = useState<{ id: string; message: string } | null>(null)
  const viewId = view.kind === 'session' ? view.id : null
  const session = viewId && loaded?.id === viewId ? loaded.session : null
  const loadError = viewId && failed?.id === viewId ? failed.message : null
  const loadedId = loaded?.id ?? null
  useEffect(() => {
    if (!viewId || loadedId === viewId) return
    let off = false
    getSession(viewId)
      .then((s) => {
        if (off) return
        setLoaded({ id: viewId, session: s })
        setFailed(null)
      })
      .catch((e: unknown) => {
        if (off) return
        // 無い話（消した・別の PC）は新しい話に戻す
        if (e instanceof ThemesApiError && e.status === 404) {
          if (placeRef.current === 'chat') navigate({ kind: 'new' }, { replace: true })
          else setView({ kind: 'new' })
        } else setFailed({ id: viewId, message: messageOf(e) })
      })
    return () => {
      off = true
    }
  }, [viewId, loadedId, navigate])

  // 未確認の図: 手番の返りのもの（すぐ使える）と、図を取り直して届いたもの（再読み込みのあとでも拾える）
  const [turnDraft, setDraft] = useState<SkyDraft | null>(null)
  const [chartTick, setChartTick] = useState(0)
  // 取り込んだ知識の台帳（取り込み元ごとの関係・絞り込み・確認）。図には合成の下書きとして足す（useSky の proposed には混ぜない）
  const ledger = useLedgers(chartTick, lang, useCallback(() => setChartTick((n) => n + 1), []))
  // 取り込み元の答えられる問い（台帳を読み直すたびに取り直す）。右の「問い」のタブと「用語」のタブが使う
  const ledgerQs = useLedgerQuestions(ledger.ledgers, lang)
  /** 図で押した台帳の語（本物の点ではないので getPoint を呼ばない。「用語」のタブで開く）。 */
  const ledgerNonce = useRef(0)
  const [ledgerFocus, setLedgerFocus] = useState<{ source: string; termId: string; nonce: number } | null>(null)
  const [busy, setBusy] = useState<Busy>(null)
  const [pendingUser, setPendingUser] = useState<string | null>(null)
  const [pendingReading, setPendingReading] = useState(false)
  // 読んでいる手番（表を添えた）の進み: 手番の id → 1 行
  const [progress, setProgress] = useState<Record<string, string>>({})
  const watching = useRef(new Map<string, JobHandle>())
  // 購読を終えた手番（id → ジョブの id）。読み直しても running のままなら再購読しない
  const finished = useRef(new Map<string, string>())
  const [interrupted, setInterrupted] = useState<Record<string, boolean>>({})
  const [error, setError] = useState<string | null>(null)
  const [composerKey, setComposerKey] = useState(0)
  // 13b: 会話の列の代わりに論文の本文を出す。ChatPane は閉じずに隠すだけ（入力欄の下書きを残す）
  const [reader, setReader] = useState<{ datasetId: string; focus: string | null } | null>(null)
  // 論文を開いたときの手番の数 — 開いているあいだに返事が来ていたら、戻ったとき末尾へ送る
  const turnsAtOpen = useRef(0)
  const [returnKey, setReturnKey] = useState(0)
  // 話を切り替える・新しい話にしたら閉じる
  useEffect(() => {
    setReader(null)
  }, [view, composerKey])
  // 右の列（「知識グラフ」の右・「チャット」の右で共通）で「問い」のタブを開いているか（関係／データは subTab が決める）
  const [graphQuestions, setGraphQuestions] = useState(false)

  // ── 点を押した 1 枚（図の点・線 → GET /api/chat/point → チャットの先頭） ──
  const [sel, setSel] = useState<PointSel | null>(null)
  const [point, setPoint] = useState<Point | null>(null)
  /** いま `point` が届いている対象（古い 1 枚が残っているあいだ、範囲の判定に使わない）。 */
  const [pointOf, setPointOf] = useState<PointSel | null>(null)
  const [pointTick, setPointTick] = useState(0)
  const [highlight, setHighlight] = useState<Highlight | null>(null)
  /** 確認済みの手番を戻した結果（手番の id → 結果）。 */
  const [undone, setUndone] = useState<Record<string, Undone>>({})
  /** 地図で押した点の id（局所の図の焦点）。 */
  const [pickedId, setPickedId] = useState<string | null>(null)
  /** 範囲（PR 11o）: 点を選ぶか「文」の行の「直す」で付く。送っても消えない。選択解除と新しいチャットで消える。 */
  const [scope, setScope] = useState<{ node: string; line?: { from: string; rel: string; to: string }; name: string } | null>(null)
  const [fixKey, setFixKey] = useState(0)
  const [subStored, setSubStored] = useState<SubTabChoice | null>(readSubTab)
  const onSelect = useCallback((next: PointSel | null) => {
    setHighlight(null)
    setSel((cur) => (sameSel(cur, next) ? cur : next))
    if (!next) {
      setPoint(null)
      setPickedId(null)
      setLedgerFocus(null)
    } else setGraphQuestions(false)
  }, [])
  const onMapSelect = useCallback(
    (next: PointSel | null, nodeId: string | null) => {
      onSelect(next)
      // onSelect は next=null で pickedId を空にする。d|（データセット）は 1 枚を出さず中身だけ変える
      setPickedId(nodeId)
      // 範囲: 用語・種類・提案の札はその点、確認済みの線はその線。データセットと選択解除は範囲なし
      const head = nodeId?.split('|')[0]
      const ownDraft = head !== 'draft' || nodeId?.split('|')[1] === session?.draft_id // 他の話の提案の札には範囲を付けない
      if (next && nodeId && ownDraft && (head === 't' || head === 'draft')) setScope({ node: nodeId, name: next.label })
      else if (next && next.kind === 'line' && !next.draft) setScope({ node: termId(next.from), line: { from: next.from, rel: next.relation, to: next.to }, name: next.label })
      else setScope(null)
    },
    [onSelect, session?.draft_id],
  )
  useEffect(() => {
    if (!sel) return
    // 薄い星（未公開）は api を呼ばず、小さな 1 枚を作る
    if (sel.kind === 'kind' && sel.thin) {
      setPoint(thinPointOf(sel))
      setPointOf(sel)
      return
    }
    let off = false
    getPoint(pointQueryOf(sel), lang)
      .then((p) => {
        if (off) return
        setPoint(p)
        setPointOf(sel)
      })
      // 取れなければ 1 枚は出さない（消えた点・壊れた返り）
      .catch(() => !off && setPoint(null))
    return () => {
      off = true
    }
  }, [sel, pointTick, lang])

  const afterChange = useCallback(() => {
    setChartTick((n) => n + 1)
    setPointTick((n) => n + 1) // 選んでいる点の文も読み直す（読み直し中は前の行を残す）
    reloadSessions()
  }, [reloadSessions])

  /** 手番・✓・戻すのあとは話をサーバから読み直して置き換える（他の手番の状態や下書きが変わるため）。読み直せなければ返りのまま。 */
  const reread = useCallback(async (id: string, applied: (cur: Session) => Session) => {
    const fresh = await getSession(id).catch(() => null)
    setLoaded((cur) => (cur && cur.id === id ? { id, session: preferReloaded(applied(cur.session), fresh) } : cur))
    return fresh
  }, [])

  /** 読んでいる手番のジョブを購読する。進みの 1 行を更新し、終わったら（失敗も）話を読み直す。 */
  const watch = useCallback(
    (sessionId: string, turnId: string, jobId: string) => {
      if (watching.current.has(turnId) || finished.current.get(turnId) === jobId) return
      setInterrupted((cur) => {
        if (!cur[turnId]) return cur
        const rest = { ...cur }
        delete rest[turnId]
        return rest
      })
      const finish = () => {
        watching.current.delete(turnId)
        finished.current.set(turnId, jobId)
        setProgress((cur) => {
          const rest = { ...cur }
          delete rest[turnId]
          return rest
        })
        void reread(sessionId, (cur) => cur).then((fresh) => {
          // 読み直してもまだ読んでいる印なら、ジョブは止まっている（サーバが次の読み直しで落とす）
          if (fresh?.turns.some((x) => x.id === turnId && x.state === 'running')) setInterrupted((cur) => ({ ...cur, [turnId]: true }))
          afterChange()
        })
      }
      watching.current.set(
        turnId,
        subscribeJob(jobId, {
          onRunning: (d) => {
            if (typeof d.message === 'string' && d.message) setProgress((cur) => ({ ...cur, [turnId]: d.message as string }))
          },
          onDone: finish,
          onError: finish,
          onCancelled: finish,
        }),
      )
    },
    [reread, afterChange],
  )
  // 話を開き直したとき、読んでいる手番があればジョブを購読し直す。閉じるとき（画面を離れる）は全部閉じる
  useEffect(() => {
    if (!session) return
    for (const j of runningJobs(session.turns)) watch(session.id, j.turnId, j.jobId)
  }, [session, watch])
  useEffect(() => {
    const open = watching.current
    return () => {
      for (const h of open.values()) h.close()
      open.clear()
    }
  }, [])

  /** 手番を送る。最初の送信では話を作り、hash を `#/t/<id>` に置き換えてから手番を送る。 */
  const runTurn = useCallback(
    async (input: TurnInput): Promise<boolean> => {
      if (busy) return false
      // 先に「チャット」へ移る（今のチャットが読み込み中・読み込めないときも、その 1 行はチャットの列に出る）
      toChat()
      if (view.kind === 'session' && !session) return false // 話を読み込み中
      setBusy('send')
      setError(null)
      setPendingUser(input.text ?? input.ask_ledger?.text ?? null)
      try {
        let s = session
        let created = false
        if (!s) {
          s = await createSession('')
          created = true
          setLoaded({ id: s.id, session: s })
          navigate({ kind: 'session', id: s.id }, { replace: true })
        }
        const id = s.id
        try {
          const res = await postTurn(id, { ...input, lang }, getActiveCredentials())
          await reread(id, (cur) => applyTurnResponse(cur, res))
          setDraft(res.draft)
          afterChange()
          return true
        } catch (e) {
          // 最初の送信で手番が通らなかったら、空の話は残さず新しい話へ戻す（入力欄の文は Composer が残す）
          if (created) {
            await deleteSession(id).catch(() => undefined)
            navigate({ kind: 'new' }, { replace: true })
            setLoaded(null)
            reloadSessions()
          }
          throw e
        }
      } catch (e) {
        setError(messageOf(e))
        return false
      } finally {
        setPendingUser(null)
        setBusy(null)
      }
    },
    [busy, view.kind, session, lang, getActiveCredentials, navigate, toChat, reread, afterChange, reloadSessions],
  )

  const onSend = useCallback((text: string) => runTurn({ text }), [runTurn])
  const onPropose = useCallback((text: string) => runTurn({ text, intent: 'propose' }), [runTurn])
  /** 入力欄から送る文。範囲の札があれば添える（送っても札は残る）。 */
  const onSendScoped = useCallback(
    (text: string) => {
      const sc: ScopeBody | undefined = scope ? { node: scope.node, ...(scope.line ? { line: scope.line } : {}) } : undefined
      return runTurn(sc ? { text, scope: sc } : { text })
    },
    [runTurn, scope],
  )
  const onSendOps = useCallback((ops: GraphOp[]) => runTurn({ ops }), [runTurn])
  const onSendAnswer = useCallback((set_answer: SetAnswerBody) => runTurn({ set_answer }), [runTurn])

  /** 新しいチャットを始める前の片づけ（選んだ点・対象・下書き・入力欄）。 */
  const resetChat = useCallback(() => {
    setSel(null)
    setPoint(null)
    setPickedId(null)
    setLedgerFocus(null)
    setScope(null)
    setHighlight(null)
    setComposerKey((n) => n + 1)
    setError(null)
    setDraft(null)
  }, [])

  // ── AI 未設定: 「取り込み」の中央に「データを添える」（かんたん）を出す ──
  const addOpen = place === 'import' && importAdd
  const openAdd = useCallback(() => navigate({ kind: 'import', add: true }), [navigate])
  const closeAdd = useCallback(() => navigate({ kind: 'import' }, { replace: true }), [navigate])
  // 閉じたら図を取り直す（かんたんの完了で `#/home?new=` → `#/graph` に転送された場合も含む）
  const prevAdd = useRef(addOpen)
  useEffect(() => {
    if (prevAdd.current && !addOpen) afterChange()
    prevAdd.current = addOpen
  }, [addOpen, afterChange])

  /**
   * 表を添える共通の流れ。話が無ければ作り、`send` で送り、読んでいる手番（ジョブ）を購読する。AI 未設定なら「取り込み」にかんたんを出す。
   * `fresh`＝「取り込み」の入口から: 今のチャットには入れず、必ず新しいチャットを作って「チャット」に移る（契約 §1 ②）。
   */
  const attachFlow = useCallback(
    async (label: string, send: (id: string) => Promise<Awaited<ReturnType<typeof postAttach>>>, names: string[], fresh = false): Promise<boolean> => {
      if (busy) return false
      if (!fresh && view.kind === 'session' && !session) return false // 話を読み込み中
      if (!isReady && !allDocumentNames(names)) { // 論文だけなら AI は要らない
        openAdd()
        return false
      }
      setBusy('send')
      setError(null)
      setPendingUser(label)
      setPendingReading(true)
      try {
        let s = fresh ? null : session
        let created = false
        if (!s) {
          s = await createSession('')
          created = true
          // チャットからは、すぐ `#/chat` を置き換える。取り込みからは、送れてから移る（失敗したら取り込みに居たまま）
          if (!fresh) {
            setLoaded({ id: s.id, session: s })
            navigate({ kind: 'session', id: s.id }, { replace: true })
          }
        }
        const id = s.id
        let res: Awaited<ReturnType<typeof postAttach>>
        try {
          res = await send(id)
        } catch (e) {
          // 例外のときだけ空の話を消す（201 で job_id が無いのは成功）
          if (created) {
            await deleteSession(id).catch(() => undefined)
            if (!fresh) setLoaded(null)
            reloadSessions()
          }
          if (isAiUnset(e)) {
            // 作った話は消したので、「取り込み」にかんたんを出す（チャットからは `#/chat/<id>` を置き換える）
            if (created && !fresh) navigate({ kind: 'import', add: true }, { replace: true })
            else openAdd()
            return false
          }
          if (created && !fresh) navigate({ kind: 'new' }, { replace: true })
          throw e
        }
        if (fresh) {
          // 送れた: 新しいチャットを開いて「チャット」に移る（履歴に積むので、戻ると取り込みへ）
          resetChat()
          setLoaded({ id, session: s })
          navigate({ kind: 'session', id })
        }
        await reread(id, (cur) => applyTurnResponse(cur, { turn: res.turn, session: res.session, draft: null }))
        if (res.job_id) watch(id, res.turn.id, res.job_id)
        afterChange()
        return true
      } catch (e) {
        setError(messageOf(e))
        return false
      } finally {
        setPendingUser(null)
        setPendingReading(false)
        setBusy(null)
      }
    },
    [busy, view.kind, session, isReady, navigate, openAdd, resetChat, reread, watch, afterChange, reloadSessions],
  )

  /** 表を添える（この PC のファイル）。 */
  const onAttach = useCallback(
    (files: File[], fresh = false): Promise<boolean> =>
      attachFlow(files.map((f) => f.name).join('\n'), (id) => postAttach(id, files, lang, getActiveCredentials()), files.map((f) => f.name), fresh),
    [attachFlow, lang, getActiveCredentials],
  )

  /** 表を添える（取り込み元の MCP サーバのファイル）。 */
  const onAttachFromSource = useCallback(
    (server: string, ids: string[], names: string[], fresh = false): Promise<boolean> =>
      attachFlow(names.join('\n'), (id) => postAttachFromSource(id, server, ids, lang, getActiveCredentials()), names, fresh),
    [attachFlow, lang, getActiveCredentials],
  )

  /** 返事の中の小さな選択を決める。続きがジョブで走る（読んでいます）。 */
  const onChoose = useCallback(
    async (turnId: string, noteIndex: number, value: string) => {
      if (!session || busy) return
      const id = session.id
      setBusy('send')
      setError(null)
      try {
        const res = await postTurn(id, { choice: { turn_id: turnId, note_index: noteIndex, value }, lang }, getActiveCredentials())
        await reread(id, (cur) => applyTurnResponse(cur, res))
        if (res.job_id) watch(id, res.turn.id, res.job_id)
        afterChange()
      } catch (e) {
        setError(messageOf(e))
      } finally {
        setBusy(null)
      }
    },
    [session, busy, lang, getActiveCredentials, reread, watch, afterChange],
  )

  /** 論文の表を 1 つ、データとして取り込む。新しい手番が走る（表を添えたときと同じ）。 */
  const onImportTable = useCallback(
    async (turnId: string, tableId: string) => {
      if (!session || busy) return
      if (!isReady) {
        openAdd() // 表の設計は AI が要る
        return
      }
      const id = session.id
      setBusy('send')
      setError(null)
      try {
        const res = await postImportTable(id, turnId, tableId, lang, getActiveCredentials())
        await reread(id, (cur) => applyTurnResponse(cur, { turn: res.turn, session: res.session, draft: null }))
        if (res.job_id) watch(id, res.turn.id, res.job_id)
        afterChange()
      } catch (e) {
        if (isAiUnset(e)) openAdd()
        else setError(messageOf(e))
      } finally {
        setBusy(null)
      }
    },
    [session, busy, isReady, openAdd, lang, getActiveCredentials, reread, watch, afterChange],
  )

  const onConfirm = useCallback(
    async (turnId: string, decisions?: BindingDecision[], only?: ConfirmOnly) => {
      if (!session || busy) return
      toChat()
      const id = session.id
      setBusy('confirm')
      setError(null)
      try {
        const res = await confirmTurn(id, turnId, lang, decisions, getActiveCredentials(), only)
        await reread(id, (cur) => applyConfirm(cur, res))
        if (res.session.draft_id === null) setDraft(null)
        afterChange()
      } catch (e) {
        setError(messageOf(e))
      } finally {
        setBusy(null)
      }
    },
    [session, busy, lang, getActiveCredentials, toChat, reread, afterChange],
  )

  const onRevert = useCallback(
    async (turnId: string) => {
      if (!session || busy) return
      const id = session.id
      setBusy('revert')
      setError(null)
      try {
        const res = await revertTurn(id, turnId, lang)
        if (res.undone) setUndone((cur) => ({ ...cur, [turnId]: res.undone as Undone }))
        await reread(id, (cur) => applyRevert(cur, res))
        setDraft(res.draft)
        afterChange()
      } catch (e) {
        // 戻せなかったものがあれば、その手番に赤い 1 行（「戻す」は残る）
        if (e instanceof RevertFailedError) setUndone((cur) => ({ ...cur, [turnId]: e.undone }))
        else setError(messageOf(e))
      } finally {
        setBusy(null)
      }
    },
    [session, busy, lang, reread, afterChange],
  )

  /** 1 枚の「戻す」: 手番の確認を取り消し、図・話・1 枚を取り直す。 */
  const onPointRevert = useCallback(
    async (p: Point) => {
      if (!p.revert || busy) return
      // 新しい手番は生まないので、その場で消す（「知識グラフ」の場所に居たまま、点が図から消える）
      const { session_id: sid, turn_id: tid } = p.revert
      setBusy('revert')
      setError(null)
      try {
        await revertTurn(sid, tid, lang)
        if (session && session.id === sid) await reread(sid, (cur) => cur)
        afterChange()
        // 取り消した点はもう無い。選んだままだと 1 枚が読めず「読み込み中…」が残るので、選択を外す
        setSel(null)
        setPoint(null)
        setPickedId(null)
        setLedgerFocus(null)
        setScope(null)
      } catch (e) {
        setError(messageOf(e))
      } finally {
        setBusy(null)
      }
    },
    [busy, lang, session, reread, afterChange],
  )
  /** 1 枚の「戻す」（確認済みの用語・線）: 外す提案の手番を足す。✓ で確定する。 */
  const onPointRemove = useCallback(
    async () => {
      if (!sel) return
      const remove = removeOf(sel)
      if (!remove) return
      await runTurn({ remove })
    },
    [sel, runTurn],
  )
  const titleOf = useCallback((id: string) => sessions?.find((x) => x.id === id)?.title || undefined, [sessions])

  const newChat = () => {
    resetChat()
    navigate({ kind: 'new' })
    layout.closeSheet()
  }
  const openSession = (id: string) => {
    setError(null)
    setScope(null)
    navigate({ kind: 'session', id })
    layout.closeSheet()
  }
  /** 左のナビ・下のタブで場所を移る。「チャット」は今のチャットへ戻る。 */
  const goPlace = (p: Place) => {
    navigate(p === 'chat' ? view : { kind: p })
    layout.closeSheet()
  }

  // ── 図の読み取り（地図・局所の図・上の 1 行・手で足すフォームが同じものを見る） ──
  const { data: skyData, retry: retrySky, tick: skyTick } = useSky(chartTick, lang)
  const chartDrafts = useMemo<SkyDraft[]>(() => (skyData.status === 'ok' ? skyData.proposed : []), [skyData])
  const skyTerms = useMemo(() => (skyData.status === 'ok' ? skyData.sky.terms.map((x) => ({ slug: x.slug, label: x.label })) : []), [skyData])

  // ── 最初に開く場所（`#/`）: チャットの一覧と図が読めてから決めて置き換える（契約 §1 ④） ──
  const sessionsKnown = sessions !== null || listError !== null
  useEffect(() => {
    if (route.kind !== 'root' || !sessionsKnown || skyData.status === 'loading') return
    const last = readLastPlace()
    navigate(
      firstPlace({
        last,
        sessions: sessions ? sessions.length : null,
        datasets: skyData.status === 'ok' ? skyData.sky.datasets.length + skyData.proposedDatasets.length : null,
        chatExists: last?.chat && sessions ? sessions.some((x) => x.id === last.chat) : null,
      }),
      { replace: true },
    )
  }, [route.kind, sessionsKnown, sessions, skyData, navigate])

  // この話の未確認の図（手で足すフォームの材料）
  const ofSession = (d: SkyDraft | null | undefined): d is SkyDraft =>
    !!d && !!session && (d.draft_id === session.draft_id || d.session_id === session.id)
  const sessionDraft = session?.draft_id ? (chartDrafts.find(ofSession) ?? (ofSession(turnDraft) ? turnDraft : null)) : null
  const handKeys = [
    ...(sessionDraft?.concepts.map((c) => c.key) ?? []),
    ...(session?.turns.flatMap((x) => x.reply.ops.map((o) => (typeof o.key === 'string' ? o.key : ''))) ?? []),
  ]
  const names = useMemo(() => nameTable(skyTerms, sessionDraft), [skyTerms, sessionDraft])
  const showHand = !!session && handFormShown(session)
  const noKey = isKeyMissing(listError)

  // ── 右の領域: 地図（基本）＋局所のパネル（補足） ──
  const okSky = skyData.status === 'ok' ? skyData : null
  const focus = useMemo(() => {
    const slugs = new Set(session?.turns.filter((x) => x.state === 'confirmed').flatMap((x) => x.commit?.minted ?? []) ?? [])
    const termIris = new Set((okSky?.sky.terms ?? []).filter((x) => slugs.has(x.slug)).map((x) => x.iri))
    return { termIris, draftIds: new Set(sessionDraft ? [sessionDraft.draft_id] : []), selectedId: pickedId }
  }, [session, okSky, sessionDraft, pickedId])
  // この話の点だけ（確認した用語と、この話の提案の札）。1 ホップや押した点の周りは入れない
  const focusIds = useMemo(() => {
    const ids = new Set<string>()
    for (const iri of focus.termIris) ids.add(termId(iri))
    for (const d of okSky?.proposed ?? []) {
      if (!focus.draftIds.has(d.draft_id)) continue
      for (const c of d.concepts) if (!c.use.startsWith('existing:')) ids.add(draftNodeId(d.draft_id, c.key))
    }
    return ids
  }, [focus, okSky])
  // 押した点の中身（ABox）: pickedId → key → fetch。sky が読み直されたら読み直す
  const attachedId = useMemo(() => [...(session?.turns ?? [])].reverse().find((x) => x.attachment)?.attachment?.dataset_id ?? null, [session])
  const contentsTarget = useMemo(() => contentsKeyOf(pickedId, okSky, session?.id ?? null, attachedId), [pickedId, okSky, session?.id, attachedId])
  const contentsKey = contentsTarget && contentsTarget !== 'unpublished' ? contentsTarget : null
  const contents = useContents(contentsKey, lang, skyTick)
  const pickedName = useMemo(() => {
    if (!pickedId) return ''
    const n = pickedId.split('|')
    if (n[0] === 't') return okSky?.sky.terms.find((x) => x.iri === n.slice(1).join('|'))?.label ?? ''
    if (n[0] === 'd') return [...(okSky?.sky.datasets ?? []), ...(okSky?.proposedDatasets ?? [])].find((d) => d.id === n[1])?.label ?? ''
    if (n[0] === 'k') {
      const iri = n.slice(2).join('|')
      for (const d of [...(okSky?.sky.datasets ?? []), ...(okSky?.proposedDatasets ?? [])]) if (d.id === n[1]) return d.kinds.find((k) => k.iri === iri)?.label ?? ''
    }
    if (n[0] === 'h') return okSky?.sky.hubs.find((h) => h.id === n[1])?.label ?? ''
    if (n[0] === 'draft') return okSky?.proposed.find((d) => d.draft_id === n[1])?.concepts.find((c) => c.key === n.slice(2).join('|'))?.label ?? ''
    return ''
  }, [pickedId, okSky])
  // ── 「文」のタブ（PR 11o） ──
  // 「データを見る」は一時の切り替え（覚えない）。同じ点のあいだだけ効く
  const [tempTab, setTempTab] = useState<{ pickedId: string | null } | null>(null)
  // 論文の点（paper）は d| でも「文」が既定（その論文が支える関係と根拠の文）。種類は用語と同じ側に寄せる
  const groupId = sel?.kind === 'paper' ? `paper|${pickedId ?? ''}` : pickedId
  const subTab: SubTab = tempTab && tempTab.pickedId === pickedId ? 'data' : subTabOf(subStored, groupId)
  const chooseSub = useCallback((v: SubTab) => {
    setTempTab(null)
    const choice: SubTabChoice = { tab: v, group: pointGroupOf(groupId) }
    setSubStored(choice)
    writeSubTab(choice)
  }, [groupId])
  const proposedTurnId = useMemo(() => [...(session?.turns ?? [])].reverse().find((x) => x.state === 'proposed')?.id ?? null, [session])
  // 文の名前: 下書きの名前に、標準の語（curie → 表示名）を足す。引けなければ rowsOfDraft が ':' の右を出す
  const rowNames = useMemo(() => {
    const m = new Map(names)
    for (const x of okSky?.sky.standards ?? []) {
      const local = x.iri.split(/[/#]/).pop() ?? ''
      if (x.prefix && local && x.label) m.set(`${x.prefix}:${local}`, x.label)
    }
    return m
  }, [names, okSky])
  const sentenceRows = useMemo<SentenceRow[]>(() => {
    if (sel) return point ? rowsOfPoint(point) : [] // 読み込み中は前の 1 枚の行が残る
    if (pickedId) return []
    return rowsOfDraft(sessionDraft, rowNames, proposedTurnId, lang)
  }, [sel, point, pickedId, sessionDraft, rowNames, proposedTurnId, lang])
  // 範囲の行が読み直した文から消えたら、点だけの範囲に戻す（rows が当てになるのは、点の 1 枚が届いているときか何も選んでいないとき）
  const rowsReliable = sel ? !!point && sameSel(pointOf, sel) : !pickedId
  useEffect(() => {
    if (!rowsReliable) return
    setScope((cur) => {
      const next = shrinkScope(cur, sentenceRows, pickedName || point?.label || '')
      return next === cur ? cur : next
    })
  }, [rowsReliable, sentenceRows, pickedName, point])
  // 範囲の点が下書きの札で、その下書きが消えた（全体の承認・戻す）ら札を外す
  useEffect(() => {
    if (!okSky) return
    setScope((cur) => {
      if (!cur?.node.startsWith('draft|')) return cur
      const id = cur.node.split('|')[1]
      return okSky.proposed.some((d) => d.draft_id === id) ? cur : null
    })
  }, [okSky])
  /** 他の話の提案の行は読むだけ。 */
  const rowEditable = useCallback((r: SentenceRow) => !r.draft || r.draft.draftId === session?.draft_id, [session?.draft_id])
  /** 下書きの概念の key → 地図の点の id（既にある語ならその用語の点）。 */
  const nodeOfKey = useCallback(
    (draftId: string, key: string): string => {
      const c = okSky?.proposed.find((d) => d.draft_id === draftId)?.concepts.find((x) => x.key === key)
      if (c?.use.startsWith('existing:')) {
        const term = okSky?.sky.terms.find((x) => x.slug === c.use.slice('existing:'.length))
        if (term) return termId(term.iri)
      }
      return draftNodeId(draftId, key)
    },
    [okSky],
  )
  const onSentencePress = useCallback(
    (row: SentenceRow | null) => {
      if (!row) return setHighlight(null)
      if (row.draft) setHighlight({ nodes: [nodeOfKey(row.draft.draftId, row.draft.from), nodeOfKey(row.draft.draftId, row.draft.to)] })
      else if (row.source && row.target) setHighlight({ iris: [row.source, row.target] })
    },
    [nodeOfKey],
  )
  const onSentenceRemove = useCallback(
    (row: SentenceRow) => {
      let run: Promise<boolean> | null = null
      if (row.draft && !row.approved) run = runTurn({ ops: [{ op: 'remove', target: 'relation', from: row.draft.from, rel: row.draft.rel, to: row.draft.to }] })
      else if (row.source && row.relation && row.target) run = runTurn({ remove: { from: row.source, relation: row.relation, to: row.target } })
      if (run) void run
    },
    [runTurn],
  )
  const onSentenceFix = useCallback(
    (row: SentenceRow) => {
      if (row.draft) setScope({ node: nodeOfKey(row.draft.draftId, row.draft.from), line: { from: row.draft.from, rel: row.draft.rel, to: row.draft.to }, name: row.text })
      else if (row.source && row.relation && row.target) setScope({ node: termId(row.source), line: { from: row.source, rel: row.relation, to: row.target }, name: row.text })
      else return
      toChat()
      setFixKey((n) => n + 1)
    },
    [nodeOfKey, toChat],
  )
  const onSentenceApprove = useCallback(
    (row: SentenceRow) => {
      if (row.draft?.turnId) void onConfirm(row.draft.turnId, undefined, { relations: [{ from: row.draft.from, rel: row.draft.rel, to: row.draft.to }] })
    },
    [onConfirm],
  )
  const removeIds = useMemo(() => new Set((okSky?.proposed ?? []).flatMap((d) => d.removals?.terms ?? []).map(termId)), [okSky])
  const highlightIds = useMemo<ReadonlySet<string> | null>(() => {
    if (!highlight || !okSky) return null
    const ids = new Set<string>()
    if ('nodes' in highlight) return highlight.nodes.length > 0 ? new Set(highlight.nodes) : null
    const iris = 'edge' in highlight ? [highlight.edge.from, highlight.edge.to] : highlight.iris
    const want = new Set(iris)
    for (const x of okSky.sky.terms) if (want.has(x.iri)) ids.add(termId(x.iri))
    if (!('edge' in highlight)) {
      for (const d of [...okSky.sky.datasets, ...okSky.proposedDatasets]) {
        if (highlight.datasetId && d.id !== highlight.datasetId) continue
        for (const k of d.kinds) if (want.has(k.iri)) ids.add(kindId(d.id, k.iri))
      }
    }
    return ids.size > 0 ? ids : null
  }, [highlight, okSky])
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const [mapH, setMapH] = useState(420)
  useLayoutEffect(() => {
    const el = scrollRef.current
    const apply = () => {
      if (layout.tabs) return setMapH(Math.round(window.innerHeight * 0.55))
      const h = el?.clientHeight ?? 0
      // 「チャット」の右は下に 1 枚と一覧が続くので半分弱。ほかの場所は入れ物いっぱい（凡例と余白の分を引く）
      if (h > 0) setMapH(Math.max(260, place === 'chat' ? Math.round(h * CHAT_MAP_RATIO) : h - MAP_CHROME_PX - (place === 'graph' ? GRAPH_FILTERS_PX : 0)))
    }
    apply()
    window.addEventListener('resize', apply)
    if (typeof ResizeObserver === 'undefined' || !el) return () => window.removeEventListener('resize', apply)
    const ro = new ResizeObserver(apply)
    ro.observe(el)
    return () => {
      window.removeEventListener('resize', apply)
      ro.disconnect()
    }
  }, [layout.tabs, addOpen, place])

  // ── 問いのタブ（PR 11l） ──
  // 取り込み元がストアに置いた問いは、台帳の行が答える（同じ問いを 2 行にしない）。数は取り込みの結果の 1 枚と同じ
  const { questions: skyQuestions, n: qAnswerable, m: qTotal } = useMemo(() => questionsForTab(okSky?.sky.questions ?? [], ledgerQs), [okSky, ledgerQs])
  const proposedQuestions = useMemo(
    () => {
      if (!sessionDraft) return []
      const own = sessionDraft.questions ?? okSky?.proposed.find((d) => d.draft_id === sessionDraft.draft_id)?.questions ?? []
      const done = new Set((okSky?.sky.questions ?? []).map((q) => normalizeQuestion(q.title)))
      return own.filter((q) => !done.has(normalizeQuestion(q)))
    },
    [okSky, sessionDraft],
  )
  /** 問いを押す: 知識グラフに切り替え、要る用語とそれに結ばれたデータの種類を光らせる。 */
  const onPickQuestion = useCallback(
    (q: SkyQuestion) => {
      const members = (okSky?.sky.terms ?? []).filter((x) => q.needs.includes(x.iri)).flatMap((x) => x.members.map((m) => m.iri))
      setHighlight({ iris: [...new Set([...q.needs, ...members])] })
      // 知識グラフが同じ列の上にあるとき（「チャット」の右・375 の「知識グラフ」）は、光った点が見えるよう上まで戻す
      if (placeRef.current === 'chat' || layout.tabs) scrollRef.current?.scrollTo?.({ top: 0 })
    },
    [okSky, layout.tabs],
  )
  /** 「答えて」: チャットへ送り、必ず Ask。 */
  const onAskQuestion = useCallback(
    (text: string) => runTurn({ text, intent: 'ask' }), // runTurn が「チャット」に移る
    [runTurn],
  )

  /** 取り込みの結果の問いを押した: AI を呼ばずに台帳で答える（入口 1）。runTurn が「チャット」に移る。 */
  const onAskLedger = useCallback(
    (q: { source: string; name: string; text: string }) =>
      q.name ? runTurn({ ask_ledger: q }) : runTurn({ text: q.text, intent: 'ask' }), // 名前の無い問い（古い返り）は今までどおり文で送る
    [runTurn],
  )
  // 答えの帯で確認が通った: 知識グラフの場所の台帳・図を読み直す（ReplyCard から窓の合図で届く）
  useEffect(() => {
    const on = () => afterChange()
    window.addEventListener(LEDGER_REVIEWED_EVENT, on)
    return () => window.removeEventListener(LEDGER_REVIEWED_EVENT, on)
  }, [afterChange])

  // 知識グラフの場所などで台帳が変わったら、チャットの答えも今の台帳で数え直す（答えの部品が合図を聞く。チャットは隠れるだけで消えない）
  useEffect(() => {
    window.dispatchEvent(new CustomEvent(LEDGER_CHANGED_EVENT))
  }, [ledger.ledgers])

  const list = (
    <SessionList
      sessions={sessions}
      error={listError}
      activeId={place === 'chat' ? viewId : null}
      onNew={newChat}
      onOpen={openSession}
      onChanged={reloadSessions}
      onDeleted={(id) => {
        if (id !== viewId) return
        // 開いていたチャットを消した: チャットの場所なら新しいチャットへ。ほかの場所では今のチャットを空にするだけ
        if (place === 'chat') navigate({ kind: 'new' }, { replace: true })
        else setView({ kind: 'new' })
      }}
    />
  )

  const turnCount = session?.turns.length ?? 0
  const closeReader = useCallback(() => {
    setReader(null)
    if (turnCount > turnsAtOpen.current) setReturnKey((n) => n + 1)
  }, [turnCount])
  const paperReaderApi = useMemo<PaperReaderApi>(
    () => ({
      open: (datasetId, focus) => {
        setError(null)
        turnsAtOpen.current = turnCount
        setReader({ datasetId, focus })
        toChat() // 論文の本文は「チャット」の中央に出る
      },
    }),
    [toChat, turnCount],
  )

  // ── 場所ごとの部品（知識グラフ・選んだ点の 1 枚・関係／データ／問い） ──
  const sourceHome = getServerSetting<{ server?: string } | null>('sourceHome')?.server ?? null
  /** 「取り込み」の知識グラフで点を押したら、「知識グラフ」に移ってその点を選ぶ。 */
  const onImportMapSelect = (next: PointSel | null, nodeId: string | null) => {
    onMapSelect(next, nodeId)
    if (next || nodeId) navigate({ kind: 'graph' })
  }
  /** 「取り込み」の一覧の行: 「知識グラフ」に移り、そのデータセットを選ぶ（データのタブに行が出る）。 */
  const openDataset = (id: string) => {
    setLedgerFocus(null)
    onMapSelect(null, `d|${id}`)
    setGraphQuestions(false)
    navigate({ kind: 'graph' })
  }
  const skyStatus = (
    <>
      {skyData.status === 'error' && (
        <div className="sky-placeholder chart-placeholder" role="alert">
          <span>{t('chart.failed')}</span>
          <button type="button" className="btn btn--sm" onClick={retrySky}>
            {t('chart.retry')}
          </button>
        </div>
      )}
      {skyData.status === 'loading' && (
        <div className="sky-placeholder chart-placeholder" role="status">
          {tsky('state.loading')}
        </div>
      )}
    </>
  )
  /** 知識グラフと凡例。3 つの場所すべてに出る（大きさと、点を押したときの行き先だけが場所で変わる）。 */
  const mapDrafts = useMemo(() => (okSky ? [...okSky.proposed, ...ledger.drafts] : []), [okSky, ledger.drafts])
  /** 知識の写しのデータセット（種類・項目）は図に出さない（台帳の語として見せる）。 */
  // 「知識グラフ」の場所の大きい図は、語と関係を見る場所: データセットの点は既定で分ける（語か関係が 1 つも無いときはオン）。小さい図は今までどおり出す
  const [datasetsPref, setDatasetsPref] = useState<boolean | null>(null)
  const wordsExist = useMemo(() => (okSky ? hasWords(okSky.sky, ledger.drafts) : false), [okSky, ledger.drafts])
  const showDatasets = place !== 'graph' || datasetsShown(datasetsPref, wordsExist)
  // 隠している間にデータセット側の点が選ばれた（チャットから来た・1 枚が開いている）: 選んだ点が図に無い状態を作らないよう、自動でオンにする
  useEffect(() => {
    if (place === 'graph' && !showDatasets && isDatasetNode(pickedId)) setDatasetsPref(true)
  }, [place, showDatasets, pickedId])
  /** 切り替え。隠すときは、データセット側の点を選んだままにしない。 */
  const onToggleDatasets = (on: boolean) => {
    if (!on && isDatasetNode(pickedId)) onMapSelect(null, null)
    setDatasetsPref(on)
  }
  // 役割はストアの札が正（/api/sky と同じ合図で 1 回読む）。台帳の行は、ストアにまだ無い語の補い
  const storeRoles = useStoreRoles(chartTick)
  const mapSky = useMemo(() => {
    if (!okSky) return undefined
    // 用語の役割は /api/sky に載らない。台帳の行（term_iri つき）から引いて、ストアの用語の点を 4 色にする
    const withRoles = withTermRoles({ ...okSky.sky, datasets: withoutCopyDatasets(okSky.sky.datasets, ledger.ledgers) }, ledger.ledgers, storeRoles)
    // 絞り込みは置いた語と線にも効かせる（ledger.filter は取り込み元・状態・関係の種類）
    const sky = filterStoreSky(withRoles, ledger.ledgers, ledger.filter)
    return showDatasets ? sky : withoutDatasetSide(sky)
  }, [okSky, ledger.ledgers, ledger.filter, showDatasets, storeRoles])
  const mapProposed = useMemo(() => (okSky && showDatasets ? withoutCopyDatasets(okSky.proposedDatasets, ledger.ledgers) : []), [okSky, ledger.ledgers, showDatasets])
  const placedByIri = useMemo(() => placedIndex(ledger.ledgers), [ledger.ledgers])
  /** 図で選んでいる点の id。台帳の語の focus は、その語がストアの用語の点になっていればその点（無ければ台帳の点）。 */
  const focusNodeId = (() => {
    if (!ledgerFocus) return null
    const iri = placedIriOf(ledger.ledgers, ledgerFocus.source, ledgerFocus.termId)
    return iri && okSky?.sky.terms.some((t) => t.iri === iri) ? termId(iri) : ledgerNodeId(ledgerFocus.source, ledgerFocus.termId)
  })()
  /** 台帳の語を押したら getPoint を呼ばず（裏に無く 404 になる）、「知識グラフ」に移ってその語を「用語」のタブで開く。 */
  const selectOnMap = (onSelectPoint: (next: PointSel | null, nodeId: string | null) => void) => (next: PointSel | null, nodeId: string | null) => {
    const l = parseLedgerNode(nodeId)
    if (!l) {
      // 置いた語（ストアの用語の点）: 今までの 1 枚を出し、下の一覧は「用語」のタブでその語を開く（両方が見える）
      const placed = nodeId?.startsWith('t|') ? placedByIri.get(nodeId.slice(2)) : undefined
      if (!placed || placeRef.current === 'chat') {
        setLedgerFocus(null)
        return onSelectPoint(next, nodeId)
      }
      onSelectPoint(next, nodeId)
      setLedgerFocus({ source: placed.source, termId: placed.termId, nonce: ++ledgerNonce.current })
      return
    }
    onMapSelect(null, null)
    setLedgerFocus({ ...l, nonce: ++ledgerNonce.current })
    if (placeRef.current !== 'graph') navigate({ kind: 'graph' })
  }
  const mapBlock = (onSelectPoint: (next: PointSel | null, nodeId: string | null) => void) =>
    okSky && (
      <>
        <MapHost
          sky={mapSky ?? okSky.sky}
          drafts={mapDrafts}
          proposedDatasets={mapProposed}
          lang={lang}
          height={mapH}
          focusIds={focusIds}
          selectedId={focusNodeId ?? pickedId}
          highlightIds={highlightIds}
          removeIds={removeIds}
          onSelect={selectOnMap(onSelectPoint)}
          showEdgeNames={place === 'graph'}
          emptyLabel={t('map.empty')}
          ariaLabel={t('map.aria')}
          fitLabel={t('map.fit')}
        />
        <MapLegend datasets={showDatasets} />
      </>
    )
  const sentencesPanel = (
    <SentencesPanel
      key={pickedId ?? ''}
      rows={sentenceRows}
      loading={!!sel && !point}
      editable={rowEditable}
      noSelection={!pickedId && !sel}
      hasTheme={!!session?.theme_id}
      busy={busy !== null}
      onPress={onSentencePress}
      onRemove={onSentenceRemove}
      onFix={onSentenceFix}
      onApprove={onSentenceApprove}
    />
  )
  const contentsPanel = <ContentsPanel target={contentsTarget} state={contents.state} onRetry={contents.retry} name={pickedName} onHighlight={setHighlight} />
  const questionsPanel = okSky && (
    <QuestionsPanel questions={skyQuestions} sky={okSky.sky} proposed={proposedQuestions} onPick={onPickQuestion} onAsk={onAskQuestion} busy={busy !== null} ledgerQuestions={ledgerQs.sources} onAskLedger={onAskLedger} />
  )
  /** 知識グラフに添える列（「知識グラフ」の右・「チャット」の右の知識グラフの下・375 では図の下）: 選んだ点の 1 枚＋「関係」「データ」「問い」。 */
  const graphSide = okSky && (
    <>
      {sel && point && (
        <div className="place-point">
          <PointCard
            key={`${point.kind}|${point.iri}|${point.label}`}
            point={point}
            busy={busy !== null}
            titleOf={titleOf}
            // 右のタブを「データ」に切り替えるだけ（チャットに文を送らない。表で見たいときは「〜を見せて」と書く）
            onContents={() => {
              setTempTab({ pickedId })
              setGraphQuestions(false)
            }}
            onRevert={(p) => void onPointRevert(p)}
            onRemove={() => void onPointRemove()}
            onHighlight={setHighlight}
          />
        </div>
      )}
      <div className="chat-rtabs chat-subtabs" role="tablist" aria-label={tq('tab.label')}>
        <button type="button" role="tab" data-testid="tab-sentences" aria-selected={!graphQuestions && subTab === 'sentences'} className={`chat-tab${!graphQuestions && subTab === 'sentences' ? ' active' : ''}`} onClick={() => { setGraphQuestions(false); chooseSub('sentences') }}>
          {t('sentences.tab')}
        </button>
        <button type="button" role="tab" data-testid="tab-data" aria-selected={!graphQuestions && subTab === 'data'} className={`chat-tab${!graphQuestions && subTab === 'data' ? ' active' : ''}`} onClick={() => { setGraphQuestions(false); chooseSub('data') }}>
          {t('sentences.dataTab')}
        </button>
        <button type="button" role="tab" data-testid="tab-questions" aria-selected={graphQuestions} className={`chat-tab${graphQuestions ? ' active' : ''}`} onClick={() => setGraphQuestions(true)}>
          {tq('tab.questions', { n: qAnswerable, m: qTotal })}
        </button>
      </div>
      {graphQuestions ? questionsPanel : subTab === 'sentences' ? sentencesPanel : contentsPanel}
    </>
  )

  /** 「知識グラフ」の場所の右: 取り込んだ知識の一覧（関係・用語・候補）。本物の点を押したときは、その 1 枚と「関係・データ・問い」を一覧の上に出す。 */
  const graphPlaceSide = (
    <GraphPlaceSide
      api={ledger}
      lang={lang}
      focus={ledgerFocus}
      onOpenImport={() => navigate({ kind: 'import' })}
      questions={ledgerQs.sources}
      onAskLedger={onAskLedger}
      busy={busy !== null}
      point={okSky && (!!pickedId || !!sel) ? graphSide : null}
      onClosePoint={() => onMapSelect(null, null)}
      getCreds={getActiveCredentials}
    />
  )

  return (
    <PaperReaderContext.Provider value={paperReaderApi}>
    <div className={`chat-app is-${place ?? 'opening'}${layout.tabs ? ' is-tabs' : ''}${layout.folded ? ' is-folded' : ''}`}>
      {layout.tabs && (
        <div className="chat-tabbar">
          {place === 'chat' ? (
            <button type="button" className="chat-icon-btn" data-testid="list-toggle" onClick={layout.toggleList} aria-label={t('list.toggle')} title={t('list.toggle')} aria-expanded={layout.sheetOpen}>
              <MenuIcon size={20} />
            </button>
          ) : (
            <span className="chat-icon-btn" aria-hidden="true" />
          )}
          <span className="chat-brand chat-tabbar-brand">
            <BrandMark size={22} />
            <BrandWordmark className="chat-brand-name" size={13.5} label={tb('brand.name')} />
          </span>
          <button type="button" className="chat-icon-btn" onClick={() => openSettings()} aria-label={ts('open')} title={ts('open')}>
            <GearIcon size={18} />
          </button>
        </div>
      )}
      {layout.sheetOpen && <button type="button" className="chat-scrim" aria-label={t('list.close')} onClick={layout.closeSheet} />}
      <aside className={`chat-list${layout.sheetOpen ? ' is-open' : ''}`} inert={layout.tabs && !layout.sheetOpen}>
        <NavRail place={place} onPlace={goPlace} folded={layout.folded} showToggle={!layout.tabs} sheet={layout.tabs} onToggle={layout.toggleList} onOpenSettings={() => openSettings()}>
          {list}
        </NavRail>
      </aside>

      {place === null && (
        <section className="chat-center place-opening">
          <p className="chat-note-line" role="status">{t('first.loading')}</p>
        </section>
      )}

      {place === 'import' && (
        <section className="chat-center place-center" data-testid="place-import">
          {addOpen ? (
            <AddPanel onClose={closeAdd} />
          ) : (
            <div className="place-scroll">
              {error && (
                <p className="promote-err place-error" role="alert">
                  {error}
                </p>
              )}
              <ImportPlace
                datasets={okSky?.sky.datasets ?? []}
                proposed={okSky?.proposedDatasets ?? []}
                status={skyData.status}
                onRetry={retrySky}
                busy={busy !== null}
                noKey={noKey}
                sourceHome={sourceHome}
                onAttach={(files) => void onAttach(files, true)}
                onAttachFromSource={(ids, names) => onAttachFromSource(sourceHome ?? '', ids, names, true)}
                onOpenDataset={openDataset}
                lang={lang}
                getCreds={getActiveCredentials}
                onChanged={() => setChartTick((n) => n + 1)}
                onAsk={onAskLedger}
                onGraph={() => goPlace('graph')}
                onOpenSettings={() => openSettings()}
              />
              {layout.tabs && <div className="place-stack">{mapBlock(onImportMapSelect)}</div>}
            </div>
          )}
        </section>
      )}

      {place === 'graph' && (
        <section className="chat-center place-center" data-testid="place-graph">
          <div className="place-scroll" ref={layout.tabs ? scrollRef : undefined}>
            <h1 className="place-title">{t('graph.title')}</h1>
            {error && (
              <p className="promote-err place-error" role="alert">
                {error}
              </p>
            )}
            <GraphFilters api={ledger} lang={lang} datasets={{ checked: showDatasets, onChange: onToggleDatasets }} />
            <div className="place-map" ref={layout.tabs ? undefined : scrollRef}>
              {skyStatus}
              {mapBlock(onMapSelect)}
            </div>
            {layout.tabs && <div className="place-stack">{graphPlaceSide}</div>}
          </div>
          {/* 375 の「チャット」には右の領域が無いので、AI 無しで手で追加するフォームはここに出す（送ると「チャット」に移る） */}
          {layout.tabs && showHand && <HandForm key={session?.id} draft={sessionDraft} nextKey={nextHandKey(handKeys)} busy={busy !== null} onSubmit={onSendOps} onAnswer={onSendAnswer} />}
        </section>
      )}

      {/* チャットの列は、ほかの場所に居るあいだも閉じずに隠す（入力欄の下書きとスクロールを残す） */}
      <section className="chat-center" data-testid="place-chat" hidden={place !== 'chat'}>
        <ReaderSlot
          reader={
            reader && (
              <PaperReader
                key={reader.datasetId}
                datasetId={reader.datasetId}
                focus={reader.focus}
                lang={lang}
                onBack={closeReader}
                onHighlight={setHighlight}
                onUnavailable={() => {
                  setReader(null)
                  setError(t('reader.unavailable'))
                }}
              />
            )
          }
          pane={
            <ChatPane
          key={composerKey}
          session={session}
          loading={!!viewId && !session && !loadError}
          loadError={loadError}
          busy={busy !== null}
          sending={busy === 'send' && pendingUser !== null}
          pendingUser={pendingUser}
          pendingReading={pendingReading}
          progress={progress}
          interrupted={interrupted}
          onAttach={(files) => onAttach(files)}
          sourceHome={sourceHome}
          onAttachFromSource={(ids, names) => onAttachFromSource(sourceHome ?? '', ids, names)}
          onChoose={(turnId, i, v) => void onChoose(turnId, i, v)}
          onImportTable={(turnId, tableId) => void onImportTable(turnId, tableId)}
          error={error}
          noKey={noKey}
          names={names}
          onSend={onSendScoped}
          onAsk={onSend}
          onPropose={onPropose}
          onConfirm={(id, d) => void onConfirm(id, d)}
          onRevert={(id) => void onRevert(id)}
          onOpenSettings={() => openSettings()}
          undone={undone}
          onHighlight={setHighlight}
          scopeBar={scope ? <ScopeBar name={scope.name} onClear={() => setScope(null)} /> : undefined}
          placeholder={scope?.line ? t('scope.fixPlaceholder') : undefined}
          focusKey={fixKey}
            returnKey={returnKey}
            />
          }
        />
      </section>

      {/* 右の領域（981px 以上）。375 では場所ごとに 1 列なので出さない */}
      {!layout.tabs && place === 'import' && (
        <section className="chat-right">
          {skyStatus}
          <div className="chat-right-scroll" ref={scrollRef}>{mapBlock(onImportMapSelect)}</div>
        </section>
      )}
      {!layout.tabs && place === 'graph' && (
        <section className="chat-right">
          <div className="chat-right-scroll">{graphPlaceSide}</div>
        </section>
      )}
      {/* 「チャット」の右は「知識グラフ」の場所と同じ部品・同じ順（知識グラフ → 1 枚 → 関係・データ・問い）。違いは大きさだけ */}
      {!layout.tabs && place === 'chat' && (
        <section className="chat-right">
          {skyStatus}
          <div className="chat-right-scroll" ref={scrollRef}>
            {mapBlock(onMapSelect)}
            {graphSide}
          </div>
          {showHand && <HandForm key={session?.id} draft={sessionDraft} nextKey={nextHandKey(handKeys)} busy={busy !== null} onSubmit={onSendOps} onAnswer={onSendAnswer} />}
        </section>
      )}
      {layout.tabs && <PlaceTabbar place={place} onPlace={goPlace} />}
    </div>
    </PaperReaderContext.Provider>
  )
}
