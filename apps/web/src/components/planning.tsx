"use client";

import { useState } from "react";
import { api, ApiError, checked, mutation, type Model } from "../lib/api";
import { Pager } from "./buyer";
import { Action, Loading, amount, money, useLoad } from "./ui";

type Recommendation = Model<"ReorderRecommendation">;

export function Planning({ openRequests }: { openRequests: () => void }) {
  const [itemId, setItemId] = useState("");
  const [comparisonId, setComparisonId] = useState<string | null>(null);
  const [offset, setOffset] = useState(0);
  const inventory = useLoad(async () => checked(await api.GET("/items")), []);
  const recs = useLoad(async () => checked(await api.GET("/reorder-recommendations", { params: { query: { offset } } })), [offset]);
  const item = inventory.value?.find(row => row.id === itemId) ?? inventory.value?.[0];
  const alternatives = inventory.value?.filter(row => row.id !== item?.id) ?? [];
  const comparison = comparisonId === null ? alternatives[0] : alternatives.find(row => row.id === comparisonId);
  return <div className="stack">
    <section className="panel">
      <div className="section-line"><h2>Demand forecast</h2></div>
      {!inventory.value ? <Loading error={inventory.error} /> : !item ? <p className="muted">Add an item to track demand.</p> : <>
        <div className="split forecast-controls">
          <label>Inventory item<select value={item.id} onChange={event => {
            if (event.target.value === comparison?.id) setComparisonId(item.id);
            setItemId(event.target.value);
          }}>
            {inventory.value.map(row => <option value={row.id} key={row.id}>{row.name}</option>)}
          </select></label>
          {alternatives.length > 0 && <label>Compare with<select value={comparison?.id ?? ""} onChange={event => setComparisonId(event.target.value)}>
            <option value="">No comparison</option>
            {alternatives.map(row => <option value={row.id} key={row.id}>{row.name}</option>)}
          </select></label>}
        </div>
        <div className={comparison ? "split forecast-grid" : "forecast-grid"}>
          {(comparison ? [item, comparison] : [item]).map(row => <section className="forecast-card" key={row.id}>
            <h3>{row.name}</h3>
            <Forecast item={row} />
          </section>)}
        </div>
      </>}
    </section>
    <section className="panel">
      <div className="section-line"><h2>Reorder recommendations</h2><button onClick={recs.reload}>Refresh</button></div>
      {!recs.value ? <Loading error={recs.error} /> : !recs.value.length ? <p className="muted">No reorder recommendations on this page.</p> :
        recs.value.map(rec => <details className="row-detail" key={rec.id}>
          <summary><span><strong>{rec.item_name}</strong><small>{String(rec.evidence.supplier_name)}</small></span>
            <span className="status status-ready">{amount(rec.recommended_qty)} {rec.base_unit}</span>
          </summary>
          <div className="details-content stack">
            <RecommendationEvidence rec={rec} />
            <div className="inline">
              <button className="primary" onClick={openRequests}>Open requests</button>
              <Action secondary action={async () => {
                await checked(await api.POST("/reorder-recommendations/{recommendation_id}/dismiss", {
                  params: { ...mutation(), path: { recommendation_id: rec.id } },
                }));
                recs.reload();
              }}>Dismiss recommendation</Action>
            </div>
          </div>
        </details>)}
      <Pager length={recs.value?.length} offset={offset} set={setOffset} />
    </section>
  </div>;
}

function Forecast({ item }: { item: Model<"ItemResponse"> }) {
  const forecast = useLoad(async () => {
    try {
      return await checked(await api.GET("/items/{item_id}/forecast", { params: { path: { item_id: item.id } } }));
    } catch (error) {
      if (error instanceof ApiError && error.code === "FORECAST_NOT_FOUND") return null;
      throw error;
    }
  }, [item.id]);
  if (forecast.value === undefined) return <Loading error={forecast.error} />;
  if (forecast.value === null) return <div className="section-line">
    <p className="muted">Waiting for the forecast worker.</p><button onClick={forecast.reload}>Refresh forecast</button>
  </div>;
  const report = forecast.value;
  const max = Math.max(0, ...report.predictions.map(row => Number(row.quantity)));
  const modelName = { xgboost: "XGBoost", moving_average: "Moving average", seasonal_naive: "Seasonal naive" }[report.model_kind];
  const modelTone = report.low_confidence ? "status-low-confidence" : report.model_kind === "xgboost" ? "status-active" : "";
  return <>
    <div className="section-line forecast-model">
      <span className={`status ${modelTone}`}>{modelName}{report.low_confidence && " · Low confidence"}</span>
      <button onClick={forecast.reload}>Refresh forecast</button>
    </div>
    <table className="forecast-table">
      <thead><tr><th scope="col">Week starting</th><th scope="col">Demand ({item.base_unit})</th></tr></thead>
      <tbody>{report.predictions.map(week => <tr key={week.week_start}>
        <th scope="row"><time dateTime={week.week_start}>{week.week_start}</time></th>
        <td><div className="forecast-value"><meter aria-hidden="true" max={max || 1} value={Number(week.quantity)} />
          <span>{amount(week.quantity)}</span></div></td>
      </tr>)}</tbody>
    </table>
    <small>Uses consumption before {report.predictions[0]?.week_start ?? "the forecast cutoff"}.</small>
    {report.model_kind === "moving_average" && report.low_confidence && <p className="forecast-note muted">
      When there are fewer than eight weeks of recent recorded demand or XGBoost is unavailable, Planning averages up to four completed weeks.
    </p>}
  </>;
}

function RecommendationEvidence({ rec }: { rec: Recommendation }) {
  const evidence = rec.evidence;
  return <dl className="proposal-terms">
    <dt>Available to plan against</dt><dd>{amount(String(evidence.on_hand))} on hand + {amount(String(evidence.on_order))} on order</dd>
    <dt>Reorder point</dt><dd>{amount(rec.reorder_point)} {rec.base_unit}, including {amount(rec.safety_stock)} safety stock</dd>
    <dt>Lead time</dt><dd>{rec.lead_time_days} days · {evidence.lead_time_source === "receipts"
      ? `${evidence.receipt_count} recorded receipts` : "Catalog estimate"}</dd>
    <dt>Supplier minimum</dt><dd>{amount(rec.moq)} {rec.base_unit}</dd>
    <dt>Estimated unit price, ex-GST</dt><dd>INR {String(evidence.unit_price)} per {rec.base_unit}</dd>
    {typeof evidence.budget_unit_price === "string" && <><dt>RFQ unit budget, ex-GST</dt><dd>INR {evidence.budget_unit_price}</dd></>}
    <dt>Estimated total</dt><dd>{money(String(evidence.estimated_total))} including GST</dd>
  </dl>;
}
