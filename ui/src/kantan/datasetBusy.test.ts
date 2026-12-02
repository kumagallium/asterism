import { afterEach, describe, expect, it, vi } from 'vitest'
import i18n from '../i18n'
import {
  appendDocument,
  appendToDataset,
  deleteDataset,
  promoteDataset,
  reinstateDataset,
  renameDataset,
  retractDataset,
} from '../galleryApi'
import { publishDatasetNames } from '../api'
import { plainError } from './errorMessages'

/**
 * 同じデータセットの別の操作の途中（409 `dataset.busy`）を受けたときの画面の扱い。
 * 押した操作は何もしていない（サーバは何も変えない）ので、画面は「待って押し直す」を言い、
 * 進行中の表示は残さず、状態を変えない（呼び元の finally が busy を戻す・一覧は読み直さない）。
 */
const BUSY_BODY = JSON.stringify({
  detail: { code: 'dataset.busy', message: 'このデータセットは、別の操作の途中です。' },
})

function busy409() {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => new Response(BUSY_BODY, { status: 409 })),
  )
}

afterEach(() => vi.unstubAllGlobals())

describe('409 dataset.busy', () => {
  it('名前の変更・追記・文書の追記も、画面の言語（英語の画面なら英語）の文で失敗する', async () => {
    busy409()
    const before = i18n.language
    try {
      for (const lng of ['ja', 'en']) {
        await i18n.changeLanguage(lng)
        const sentence = i18n.t('gallery:api.datasetBusy')
        expect(sentence).not.toMatch(/HTTP|\{/)
        await expect(renameDataset('d', 'x')).rejects.toThrow(sentence)
        await expect(appendToDataset('d', [new File(['x'], 'a.csv')])).rejects.toThrow(sentence)
        await expect(appendDocument('d', new File(['x'], 'a.xml'))).rejects.toThrow(sentence)
      }
      expect(i18n.t('gallery:api.datasetBusy')).toMatch(/^Another action is in progress/)
    } finally {
      await i18n.changeLanguage(before)
    }
  })

  it('かんたんの公開（先に名前を変えてから公開）は、名前の変更が 409 なら公開へ進まない', async () => {
    const calls: string[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        calls.push(String(url))
        return new Response(BUSY_BODY, { status: 409 })
      }),
    )
    // KantanWizard.runPublish と同じ順（rename → promote。rename が投げれば promote は呼ばれない）
    await expect(
      (async () => {
        await renameDataset('d', 'x')
        await promoteDataset('d')
      })(),
    ).rejects.toThrow(i18n.t('gallery:api.datasetBusy'))
    expect(calls.length).toBe(1)
    expect(calls[0]).toMatch(/\/rename$/)
  })

  it('かんたんの止まったカードは「待って押し直す」（hint: wait）になる', () => {
    const raw = `promote failed (HTTP 409): ${BUSY_BODY}`
    const plain = plainError(raw)
    expect(plain.hint).toBe('wait')
    expect(plain.title).toBe('kantan:s5.plain.datasetBusyTitle')
    expect(plain.body).toBe('kantan:s5.plain.datasetBusyBody')
    expect(plainError('publish names failed (HTTP 409): ' + BUSY_BODY).hint).toBe('wait')
  })

  it('カタログの取り下げ・戻す・削除は、画面の言語の文で失敗する（HTTP の殻に包まない）', async () => {
    busy409()
    const sentence = i18n.t('gallery:api.datasetBusy')
    expect(sentence).not.toBe('gallery:api.datasetBusy')
    expect(sentence).not.toMatch(/HTTP|\{/)
    await expect(retractDataset('d')).rejects.toThrow(sentence)
    await expect(reinstateDataset('d')).rejects.toThrow(sentence)
    await expect(deleteDataset('d')).rejects.toThrow(sentence)
  })

  it('公開・名前だけの公開・追記は、失敗として投げる（成功の形を返さない）', async () => {
    busy409()
    await expect(promoteDataset('d')).rejects.toThrow(/dataset\.busy/)
    await expect(publishDatasetNames('d')).rejects.toThrow(/dataset\.busy/)
    await expect(appendToDataset('d', [new File(['x'], 'a.csv')])).rejects.toBeDefined()
  })

  it('ja と en の文に、内部の名前が無い', () => {
    for (const lng of ['ja', 'en']) {
      for (const key of [
        'gallery:api.datasetBusy',
        'kantan:s5.plain.datasetBusyTitle',
        'kantan:s5.plain.datasetBusyBody',
      ]) {
        const text = i18n.t(key, { lng })
        expect(text).not.toBe(key)
        expect(text).not.toMatch(/錠|控え|外側|戸口|\block\b|outer|\brun\b/i)
      }
    }
  })
})
