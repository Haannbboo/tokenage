import type { CSSProperties } from 'react'
import type { UsageRow } from '../types'
import type { RequestLogColumnId } from '../hooks/useRequestLogColumns'
import { t } from '../i18n'
import { EffortLevel } from '../effort'
import { formatCost, formatLatency, formatNumber, formatRate, formatSpeed, formatTime, value, getProviderIcon, getModelIcon, getSourceDisplayName, getSourceIcon, shortSessionId, ToolBadge, formatModelName, formatProviderName, modelColor, providerColor } from '../utils'

type RequestCellOptions = { tz?: string; colWidths: { model: number; device: number }; hoveredSession: string | null; setSessionFilter: (id: string) => void; recalculatingId: string | null; handleRecalculateCost: (id: string) => Promise<void>; stopToolPropagation?: boolean }

export function renderRequestCell(row: UsageRow, columnId: RequestLogColumnId | 'tokens' | 'latency', { tz, colWidths, hoveredSession, setSessionFilter, recalculatingId, handleRecalculateCost, stopToolPropagation }: RequestCellOptions) {
    switch (columnId) {
      case 'tokens':
        return <td>{formatNumber(row.total_tokens ?? ((row.prompt_tokens ?? 0) + (row.completion_tokens ?? 0)))}</td>
      case 'latency':
        return <td>{formatLatency(row.latency_ms)}</td>
      case 'time':
        return <td style={{ color: 'var(--text-secondary)' }}>{formatTime(row.ts, tz)}</td>
      case 'model':
        return (
          <td style={{ padding: '8px' }}>
            <div className="entity-badge mono tinted" style={{ '--tint': modelColor(row.model), maxWidth: colWidths.model - 10, cursor: 'pointer' } as CSSProperties} title={row.model}>
              {getModelIcon(row.model)}
              <span style={{
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap'
              }}>
                {formatModelName(row.model)}
              </span>
            </div>
          </td>
        )
      case 'effort':
        return <td>{row.effort && <EffortLevel effort={row.effort} />}</td>
      case 'provider':
        return (
          <td style={{ padding: '8px' }}>
            <div className="entity-badge tinted" style={{ '--tint': providerColor(row.provider) } as CSSProperties}>
              {getProviderIcon(row.provider)}
              {formatProviderName(row.provider)}
            </div>
          </td>
        )
      case 'source': {
        const source = row.client_source || ''
        const label = getSourceDisplayName(source)
        const iconLabel = label !== source ? label : undefined
        return (
          <td title={iconLabel} aria-label={iconLabel} style={{ padding: '8px', paddingLeft: '16px' }}>
            <div style={{
              display: 'inline-flex',
              alignItems: 'center',
              maxWidth: '120px',
            }}>
              {getSourceIcon(source) ?? (
                <span className="entity-badge">
                  {label || '—'}
                </span>
              )}
            </div>
          </td>
        )
      }
      case 'device':
        return (
          <td style={{ color: row.device_name ? 'var(--text-secondary)' : 'var(--text-muted)', maxWidth: colWidths.device, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={row.device_name ?? undefined}>
            {row.device_name ?? t('Unknown')}
          </td>
        )
      case 'session':
        return (
          <td className="request-log-session-cell">
            {row.session_id ? (() => {
              const sessionId = row.session_id
              return (
                <div className="request-log-session-actions">
                  <button
                    type="button"
                    className={`request-log-session-filter${hoveredSession === sessionId ? ' session-hover-active' : ''}`}
                    title={sessionId}
                    aria-label={`${t('Filter logs by session')}: ${sessionId}`}
                    onClick={(e) => { e.stopPropagation(); setSessionFilter(sessionId) }}
                  >
                    {shortSessionId(sessionId)}
                  </button>
                </div>
              )
            })() : (
              <span className="request-log-session-empty">&mdash;</span>
            )}
          </td>
        )
      case 'input':
        return (
          <td className="tok-cell">
            <div className="tok-split">
              <div className="tok-main">
                {formatNumber(row.prompt_tokens)}
                <small>{t('tokens')}</small>
              </div>
              <div className="tok-notes">
                {value(row.cached_tokens) > 0 && (
                  <div className="tok-cached">
                    {/* cache_creation_tokens is disjoint from prompt_tokens (Anthropic semantics),
                        so it's added to the denominator for a true hit rate. */}
                    {t('Cache read')} {formatNumber(row.cached_tokens)} ({Math.round((value(row.cached_tokens) / ((value(row.prompt_tokens) + value(row.cache_creation_tokens)) || 1)) * 100)}%)
                  </div>
                )}
                {value(row.cache_creation_tokens) > 0 && (
                  <div className="tok-write">
                    {t('Cache write')} {formatNumber(row.cache_creation_tokens)}
                  </div>
                )}
              </div>
            </div>
            <div className="tok-bar" aria-hidden="true">
              <div className="tok-bar-cached" style={{ width: `${(value(row.cached_tokens) / (value(row.total_tokens) || 1)) * 100}%` }} />
              <div className="tok-bar-input" style={{ width: `${(Math.max(0, value(row.prompt_tokens) - value(row.cached_tokens)) / (value(row.total_tokens) || 1)) * 100}%` }} />
              <div className="tok-bar-write" style={{ width: `${(value(row.cache_creation_tokens) / (value(row.total_tokens) || 1)) * 100}%` }} />
              <div className="tok-bar-output" style={{ width: `${(value(row.completion_tokens) / (value(row.total_tokens) || 1)) * 100}%` }} />
            </div>
          </td>
        )
      case 'output':
        return (
          <td className="tok-cell">
            <div className="tok-split">
              <div>{formatNumber(row.completion_tokens)}</div>
              {value(row.reasoning_tokens) > 0 && (
                <div className="tok-notes">
                  {t('Reasoning')} {formatNumber(row.reasoning_tokens)} ({Math.min(Math.round((value(row.reasoning_tokens) / (value(row.completion_tokens) || 1)) * 100), 100)}%)
                </div>
              )}
            </div>
            {value(row.reasoning_tokens) > 0 && (
              <div className="tok-bar" aria-hidden="true">
                <div className="tok-bar-reasoning" style={{ width: `${Math.min((value(row.reasoning_tokens) / (value(row.completion_tokens) || 1)) * 100, 100)}%` }} />
              </div>
            )}
          </td>
        )
      case 'cost':
        return (
          <td style={{ padding: '8px' }}>
            {(() => {
              const total = value(row.total_cost_usd);
              const isRecalculating = recalculatingId === row.id;
              const costValueClass = isRecalculating ? 'cost-recalculating' : '';
              const handleCostClick = (e: React.MouseEvent) => {
                e.stopPropagation();
                void handleRecalculateCost(row.id);
              };

              const prompt = value(row.prompt_tokens);
              const cached = value(row.cached_tokens);
              const cacheCreation = value(row.cache_creation_tokens);
              const hourlyWrites = value(row.cache_creation_1h_tokens);
              const outputCost = value(row.output_cost_usd);

              // The backend splits input cost by component at record time using
              // the selected pricing tier; use those values directly instead of
              // re-deriving them from input_cost_usd by token ratios.
              const actualInputCost = value(row.normal_input_cost_usd);
              const cacheCost = value(row.cache_read_cost_usd);
              const cacheWriteCost = value(row.cache_write_cost_usd);

              const uncachedTokens = Math.max(0, prompt - cached);
              const completionTokens = value(row.completion_tokens);

              // Rates and provenance come from the backend's pricing snapshot so
              // they reflect exactly how this row was priced.
              const pricing = row.pricing;

              return (
                <div className="has-tooltip" style={{ borderBottom: 'none' }}>
                  <button
                    type="button"
                    className={`cost-recalc-btn ${costValueClass}`}
                    style={{ color: 'var(--text-primary)', fontWeight: 500 }}
                    onClick={handleCostClick}
                    aria-label={t('Click to recalculate')}
                  >
                    {formatCost(total)}
                  </button>
                  {row.cost_estimated && (
                    <span
                      title={t('Estimated: priced from current rates, not a stored snapshot')}
                      style={{
                        marginLeft: '4px',
                        fontSize: '10px',
                        color: 'var(--badge-warn-text)',
                      }}
                    >
                      est.
                    </span>
                  )}
                  <div className="tooltip-text cost-tooltip">
                    <div className="cost-tooltip-rows">
                      <div className="cost-tooltip-row">
                        <span className="cost-tooltip-label">{t('Input:')}</span>
                        <div className="cost-tooltip-amount">
                          <div>{formatCost(actualInputCost)}</div>
                          {pricing && (
                            <div className="cost-tooltip-detail">{formatNumber(uncachedTokens)} tokens x {formatRate(pricing.input)}</div>
                          )}
                        </div>
                      </div>
                      <div className="cost-tooltip-row">
                        <span className="cost-tooltip-label">{t('Output:')}</span>
                        <div className="cost-tooltip-amount">
                          <div>{formatCost(outputCost)}</div>
                          {pricing && (
                            <div className="cost-tooltip-detail">{formatNumber(completionTokens)} tokens x {formatRate(pricing.output)}</div>
                          )}
                        </div>
                      </div>
                      {cacheCost > 0 && (
                        <div className="cost-tooltip-row">
                          <span className="cost-tooltip-label">{t('Cache:')}</span>
                          <div className="cost-tooltip-amount">
                            <div style={{ color: 'var(--color-green)' }}>{formatCost(cacheCost)}</div>
                            {pricing && (
                              <div className="cost-tooltip-detail">{formatNumber(cached)} tokens x {formatRate(pricing.cache_read)}</div>
                            )}
                          </div>
                        </div>
                      )}
                      {cacheWriteCost > 0 && (
                        <div className="cost-tooltip-row">
                          <span className="cost-tooltip-label">{t('Cache write:')}</span>
                          <div className="cost-tooltip-amount">
                            <div style={{ color: 'var(--color-yellow)' }}>{formatCost(cacheWriteCost)}</div>
                            {pricing && hourlyWrites > 0 ? (
                              <>
                                {cacheCreation > hourlyWrites && (
                                  <div className="cost-tooltip-detail">5m {formatNumber(cacheCreation - hourlyWrites)} tokens x {formatRate(pricing.cache_write ?? 0)}</div>
                                )}
                                <div className="cost-tooltip-detail">1h {formatNumber(hourlyWrites)} tokens x {formatRate(pricing.cache_write_1h ?? pricing.cache_write ?? 0)}</div>
                              </>
                            ) : pricing && pricing.cache_write !== null && (
                              <div className="cost-tooltip-detail">{formatNumber(cacheCreation)} tokens x {formatRate(pricing.cache_write)}</div>
                            )}
                          </div>
                        </div>
                      )}
                      <div className="cost-tooltip-row cost-tooltip-total">
                        <span className="cost-tooltip-label">{t('Total:')}</span>
                        <span>{formatCost(total)}</span>
                      </div>
                      {pricing && (
                        <div className="cost-tooltip-meta">
                          <div>
                            {t('Source:')} {pricing.source ?? t('unknown')}
                            {pricing.estimated && ` (${t('estimated')})`}
                          </div>
                          {pricing.tier && (
                            <div>
                              {t('Tier:')} {formatNumber(pricing.tier.min_tokens)}
                              {pricing.tier.max_tokens === null ? '+' : `–${formatNumber(pricing.tier.max_tokens)}`} {t('tokens')}
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                    <div className="cost-tooltip-footer">{t('Click to recalculate')}</div>
                  </div>
                </div>
              );
            })()}
          </td>
        )
      case 'speed':
        return (
          <td style={{ padding: '8px', fontWeight: 600 }}>
            {(() => {
              const tokens = row.completion_tokens ?? row.total_tokens
              const latency = value(row.latency_ms)
              const speed = formatSpeed(tokens, latency)
              return speed ? (
                <span title={`${formatNumber(tokens)} tokens / ${formatLatency(latency)}`}>
                  <span>{speed.split(' ')[0]}</span>
                  <span style={{ fontSize: '11px', color: 'var(--text-muted)', fontWeight: 400, marginLeft: '3px' }}>{speed.split(' ')[1]}</span>
                </span>
              ) : <span style={{ color: 'var(--text-muted)', fontSize: '12px', fontWeight: 400 }}>—</span>
            })()}
          </td>
        )
      case 'status':
        return (
          <td>
            <span className={`badge ${value(row.status) >= 400 ? 'badge-error' : 'badge-success'}`}>
              {row.status ?? '200'}
            </span>
          </td>
        )
      case 'tool':
        return (
          <td>
            {row.tool_names ? (
              <div style={{ display: 'flex', gap: '3px', flexWrap: 'wrap' }} onClick={stopToolPropagation ? e => e.stopPropagation() : undefined}>
                {(row.tool_names as string).split(',').filter(Boolean).map((name: string, i: number) => (
                  <ToolBadge key={i} name={name} />
                ))}
              </div>
            ) : null}
          </td>
        )
      default:
        return <td />
    }
  }
