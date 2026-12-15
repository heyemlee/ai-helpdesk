import { useEffect, useState } from 'react'
import type { DataRoute } from '@/lib/route'
import { AskPage } from './AskPage'
import { ExplorePage } from './ExplorePage'
import { HistoryPage } from './HistoryPage'
import { RunPage } from './RunPage'
import './data.css'

/**
 * 数据：SQL Agent 的那一半控制台（原来是 SQL Agent 自己挂在 / 上的页面）。
 *
 * 所有请求都走 /sql-api/（api/sql/client.ts），浏览器手里没有 SQL Agent 的 Key。
 *
 * 问数页切走时只隐藏不卸载：一个问题可能要跑几十秒，去数据浏览里查一眼表，回来不能丢；
 * 别的几页每次进来重新取，本来就该是新的。
 */
export function DataPanel({ route }: { route: DataRoute }) {
  const [askMounted, setAskMounted] = useState(route.page === 'ask')
  useEffect(() => { if (route.page === 'ask') setAskMounted(true) }, [route.page])

  return (
    <div className="admin data">
      {askMounted && <div className="data-ask-slot" hidden={route.page !== 'ask'}><AskPage active={route.page === 'ask'} /></div>}
      {route.page === 'explore' && (
        <ExplorePage database={route.database ?? ''} table={route.table ?? ''} query={route.query} />
      )}
      {route.page === 'history' && <HistoryPage />}
      {route.page === 'run' && <RunPage runId={route.runId} />}
    </div>
  )
}
