"""Esquema Pydantic de `config.yaml`. Valida universo de activos y reglas personales."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

AssetClass = Literal["equity", "bond", "commodity", "crypto", "real_estate", "private_markets", "other"]
Action = Literal["no_extra", "small_extra", "normal_extra", "staged_extra"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReportConfig(_Strict):
    title: str = "Informe de inversión"
    currency: str = "EUR"
    language: str = "es"
    output_dir: str = "reports"


class TierFractions(_Strict):
    """Fracción de `max_single_buy_eur` asignada a cada nivel de recomendación."""

    small_extra: float = Field(0.33, gt=0, le=1)
    normal_extra: float = Field(0.66, gt=0, le=1)
    staged_extra: float = Field(1.0, gt=0, le=1)


class RulesConfig(_Strict):
    tactical_budget_eur: float = Field(300, gt=0, description="Capital de referencia que el informe reparte entre las entradas")
    max_single_buy_eur: float = Field(300, gt=0)
    max_assets_with_extra: int = Field(2, ge=1)
    min_score_for_extra: int = Field(6, ge=0, le=10)
    min_ticket_eur: float = Field(50, ge=0)
    rounding_eur: float = Field(10, gt=0)
    tier_fractions: TierFractions = TierFractions()
    staged_tranches: int = Field(3, ge=2, le=6)
    staged_interval_days: int = Field(14, ge=1)
    momentum_chase_return_12m_pct: float = Field(30.0, description="Rentabilidad 12m (EUR) a partir de la cual se exige valuación no cara")
    min_cash_buffer_months: int = Field(6, ge=0)
    horizon_years: int = Field(10, ge=1)

    @model_validator(mode="after")
    def _check_budget(self) -> RulesConfig:
        if self.max_single_buy_eur > self.tactical_budget_eur:
            raise ValueError("max_single_buy_eur no puede superar tactical_budget_eur")
        return self


class DataConfig(_Strict):
    history_period: str = "5y"
    recent_high_window_days: int = Field(365, ge=30, description="Ventana (días naturales) del máximo reciente para el drawdown")
    stale_after_days: int = Field(5, ge=1)
    min_observations: int = Field(200, ge=20)
    price_cache_ttl_hours: float = Field(12, ge=0)
    fundamentals_cache_ttl_hours: float = Field(24, ge=0)
    convert_to_report_currency: bool = True
    macro_data: bool = Field(True, description="Series macro de FRED y CAPE de Shiller (fuentes públicas sin clave)")
    macro_cache_ttl_hours: float = Field(24, ge=0)


class SearchQuery(_Strict):
    query: str
    time_range: Literal["day", "week", "month", "year"] = "week"


class ResearchConfig(_Strict):
    enabled: bool = True
    provider: Literal["tavily"] = "tavily"
    max_searches_per_run: int = Field(20, ge=0)
    results_per_query: int = Field(5, ge=1, le=20)
    search_depth: Literal["basic", "advanced"] = "basic"
    cache_ttl_hours: float = Field(12, ge=0)
    snippet_chars: int = Field(900, ge=100)
    macro_queries: list[SearchQuery] = Field(default_factory=list)
    events_queries: list[SearchQuery] = Field(default_factory=list)
    asset_query_template: str = "{search_terms} market outlook valuation sentiment"
    preferred_domains: dict[str, list[str]] = Field(
        default_factory=dict, description="Webs a las que se limita cada búsqueda, por ámbito: 'macro', 'events' o clase de activo")
    min_preferred_results: int = Field(2, ge=0, description="Con menos resultados en las webs preferidas se repite sin restricción (si queda presupuesto)")

    @field_validator("preferred_domains")
    @classmethod
    def _check_domain_scopes(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        valid = {"macro", "events", *AssetClass.__args__}
        unknown = sorted(set(value) - valid)
        if unknown:
            raise ValueError(f"ámbitos desconocidos en preferred_domains: {unknown}. Válidos: {sorted(valid)}")
        return value


class LLMConfig(_Strict):
    provider: Literal["anthropic", "openai"] = "anthropic"
    model: str | None = Field(None, description="None = modelo por defecto del proveedor (o variable LLM_MODEL)")
    effort: Literal["low", "medium", "high", "xhigh", "max"] = Field("medium", description="Solo Anthropic: profundidad de razonamiento")
    max_retries: int = Field(2, ge=0, le=5)
    timeout_seconds: float = Field(180, gt=0)
    max_concurrency: int = Field(3, ge=1, le=10)
    tracing: bool = Field(False, description="Solo OpenAI: enviar trazas a la plataforma de OpenAI")


class DefaultsConfig(_Strict):
    benchmark_ticker: str = "IWDA.AS"


class AssetConfig(_Strict):
    id: str = Field(pattern=r"^[a-z0-9_]+$")
    name: str
    ticker: str
    asset_class: AssetClass
    category: str = ""
    currency: str = Field("USD", pattern=r"^[A-Z]{3}$")
    benchmark_ticker: str | None = None
    valuation_proxy_ticker: str | None = Field(None, description="ETF del que leer PER/yield si el ticker es un índice")
    search_terms: str | None = None
    preferred_domains: list[str] | None = Field(None, description="Sustituye a research.preferred_domains[asset_class] para este activo")
    cape_reference: Literal["sp500"] | None = Field(None, description="Serie CAPE aplicable al activo (solo si replica ese índice)")
    enabled: bool = True
    notes: str = ""

    @property
    def search_label(self) -> str:
        return self.search_terms or self.name


class TrendStrategyConfig(_Strict):
    """Estrategia experimental de seguimiento de tendencia (filtro SMA + ruptura de máximos + stop ATR).

    Todo se calcula en Python sobre OHLC diario; no interviene el LLM. Los importes van en `currency`,
    que debe coincidir con `report.currency` (sin conversión de divisa en el tamaño).
    """

    name: str
    ticker: str
    isin: str | None = None
    currency: str = Field("EUR", pattern=r"^[A-Z]{3}$")
    asset_id: str | None = Field(None, description="Activo al que acompaña: la sección sale en los informes que lo incluyen")
    history_period: str = "max"
    filter_sma: int = Field(200, ge=20, description="Filtro: cierre por encima de la media de N sesiones")
    entry_breakout: int = Field(20, ge=5, description="Entrada: cierre por encima del máximo de las N sesiones previas")
    exit_low: int = Field(10, ge=2, description="Salida: cierre por debajo del mínimo de las N sesiones previas")
    atr_window: int = Field(20, ge=5)
    atr_multiple: float = Field(2.0, gt=0, description="Stop inicial = entrada − atr_multiple × ATR")
    capital_eur: float = Field(10000, gt=0)
    risk_pct: float = Field(1.0, gt=0, le=5, description="% del capital que se arriesga por operación (incluidos costes)")
    commission_pct: float = Field(0.1, ge=0, description="Comisión por operación (% del nominal)")
    commission_min_eur: float = Field(0.0, ge=0)
    spread_pct: float = Field(0.05, ge=0, description="Diferencial compra-venta completo (%); se paga la mitad en cada lado")
    exchange_tz: str = "Europe/Berlin"
    session_close: str = Field("17:35", pattern=r"^\d{2}:\d{2}$", description="Antes de esta hora la vela del día se descarta por incompleta")
    chart_sessions: int = Field(260, ge=60)
    enabled: bool = True

    @model_validator(mode="after")
    def _check_windows(self) -> TrendStrategyConfig:
        if self.exit_low >= self.entry_breakout:
            raise ValueError("exit_low debe ser menor que entry_breakout")
        return self


class RegimeStrategyConfig(_Strict):
    """Régimen semanal del S&P 500: salir solo en mercado bajista, con salida de emergencia por pánico (VIX). Exposición 0/100%
    entre un fondo indexado y un monetario.

    Señales sobre velas diarias de `ticker` (SPY) y `vix_ticker`, decididas solo al cierre semanal. Ver src/quant/regime.py.
    """

    name: str
    ticker: str = "SPY"
    vix_ticker: str | None = Field("^VIX", description="Sin VIX no hay salida de emergencia")
    asset_id: str | None = Field(None, description="Activo al que acompaña (página de la web)")
    vehicle: str = Field("Fondo indexado S&P 500 ↔ fondo monetario EUR (traspasos)", description="Cómo se ejecuta")
    history_period: str = "max"
    sma_fast: int = Field(10, ge=2, description="Media rápida en semanas (reentrada rápida tras una emergencia)")
    sma_slow: int = Field(40, ge=10, description="Media lenta en semanas: la que decide")
    slope_weeks: int = Field(4, ge=1, description="Mercado bajista: la media lenta está más baja que hace N semanas")
    enter_band_pct: float = Field(1.0, ge=0, le=10, description="Entrar al 100% si el cierre semanal queda este % sobre la media lenta")
    vix_emergency: float = Field(35.0, gt=0, description="Salida de emergencia: VIX al cierre semanal por encima, con el cierre bajo la media")
    panic_week_drop_pct: float = Field(3.5, gt=0, description="Semana estirada: caída semanal ≥ este %, aplaza una semana la salida bajista")
    panic_rsi: float = Field(30.0, gt=0, lt=100, description="Semana estirada: RSI diario por debajo")
    rsi_window: int = Field(14, ge=2)
    fast_reentry_after_emergency: bool = Field(True, description="Tras una salida de emergencia, entrar también con un cierre sobre la SMA rápida")
    dd_window: int = Field(25, ge=5, description="Ventana de sesiones para contar días de distribución")
    dd_drop_pct: float = Field(0.2, gt=0, description="Caída mínima (%) de un día de distribución")
    dd_reduce: int = Field(7, ge=1, description="Días de distribución en la ventana que cuentan como aviso (contexto)")
    dd_aligned_max: int = Field(5, ge=0, description="Máximo de días de distribución para considerar el flujo alineado")
    cmf_window: int = Field(20, ge=5)
    obv_weeks: int = Field(10, ge=2, description="Divergencia OBV: precio sube y OBV baja frente a hace N semanas")
    execution_lag: int = Field(2, ge=0, description="Sesiones entre la decisión del viernes y la ejecución del traspaso (backtest)")
    cash_rate_pct: float = Field(0.0, ge=0, description="Rentabilidad anual supuesta del monetario en el backtest")
    exchange_tz: str = "America/New_York"
    session_close: str = Field("16:30", pattern=r"^\d{2}:\d{2}$", description="Antes de esta hora la vela del día se descarta por incompleta")
    chart_weeks: int = Field(156, ge=40)
    enabled: bool = True

    @model_validator(mode="after")
    def _check(self) -> RegimeStrategyConfig:
        if self.sma_fast >= self.sma_slow:
            raise ValueError("sma_fast debe ser menor que sma_slow")
        if self.dd_aligned_max >= self.dd_reduce:
            raise ValueError("dd_aligned_max debe ser menor que dd_reduce")
        return self


class VcpMarketConfig(_Strict):
    """Horario de un mercado del universo VCP: antes del cierre se descarta la vela del día por incompleta."""

    exchange_tz: str
    session_close: str = Field(pattern=r"^\d{2}:\d{2}$")
    session_open: str = Field("09:00", pattern=r"^\d{2}:\d{2}$", description="Apertura real (alertas intradía: estimación del volumen)")
    market_close: str = Field("17:30", pattern=r"^\d{2}:\d{2}$", description="Cierre real; `session_close` lleva margen por el retraso de los datos")
    currency: str = Field("EUR", pattern=r"^[A-Z]{3}$", description="Divisa de cotización; si no es EUR, la web da la orientación en euros")


class VcpScreenConfig(_Strict):
    """Screening de patrones de contracción de volatilidad (VCP, Minervini) sobre un universo de acciones en CSV.

    Trend Template + detección de contracciones sobre velas diarias. Ver src/quant/vcp.py y estrategias/vcp.md.
    """

    name: str = "Candidatos VCP"
    universe: str = Field("estrategias/vcp_universo.csv", description="CSV con columnas ticker,nombre,mercado,sector,indices")
    history_period: str = Field("2y", description="Hacen falta al menos 222 sesiones (SMA200 y su pendiente)")
    markets: dict[str, VcpMarketConfig] = Field(default_factory=lambda: {
        "EE. UU.": VcpMarketConfig(exchange_tz="America/New_York", session_close="16:30", session_open="09:30",
                                     market_close="16:00", currency="USD"),
        "Europa": VcpMarketConfig(exchange_tz="Europe/Berlin", session_close="17:45"),
    }, description="La fuerza relativa se mide dentro de cada mercado")
    sma_short: int = Field(50, ge=5)
    sma_mid: int = Field(150, ge=10)
    sma_long: int = Field(200, ge=20)
    sma_long_slope_days: int = Field(22, ge=1, description="La SMA larga debe estar más alta que hace N sesiones")
    min_above_low_pct: float = Field(30.0, ge=0, description="Cierre al menos este % sobre el mínimo de 52 semanas")
    max_below_high_pct: float = Field(25.0, ge=0, le=100, description="Cierre como mucho este % bajo el máximo de 52 semanas")
    rs_min_percentile: float = Field(70.0, ge=0, le=100, description="Percentil mínimo de fuerza relativa dentro de su mercado")
    min_avg_turnover: float = Field(5_000_000, ge=0, description="Negociación media diaria mínima (precio × volumen, divisa local)")
    swing_window: int = Field(5, ge=2, description="Sesiones a cada lado para confirmar un máximo o mínimo de giro")
    base_min_sessions: int = Field(20, ge=5)
    base_max_sessions: int = Field(130, ge=20)
    min_contractions: int = Field(2, ge=2)
    max_contractions: int = Field(6, ge=2)
    min_depth_pct: float = Field(2.0, ge=0, description="Retrocesos menores se consideran ruido dentro de la contracción")
    contraction_ratio_max: float = Field(0.9, gt=0, le=1, description="Cada contracción como mucho este múltiplo de la anterior")
    max_first_depth_pct: float = Field(35.0, gt=0)
    max_last_depth_pct: float = Field(10.0, gt=0)
    require_volume_dryup: bool = Field(True, description="Volumen medio de la última contracción < el de la primera")
    near_pivot_pct: float = Field(5.0, gt=0, description="'Cerca del pivote' si el cierre está como mucho este % por debajo")
    max_extended_pct: float = Field(5.0, gt=0, description="Tras la ruptura, 'extendida' si el cierre supera el pivote en más de este %")
    breakout_lookback: int = Field(5, ge=1, description="Sesiones hacia atrás en las que se buscan rupturas recientes")
    breakout_volume_ratio: float = Field(1.4, gt=0, description="Ruptura confirmada si el volumen supera este múltiplo de la media")
    max_entry_risk_pct: float = Field(8.0, gt=0, description="Tras la ruptura, entrada posible solo si el stop queda como mucho este % bajo el cierre")
    vol_short: int = Field(10, ge=2)
    vol_long: int = Field(50, ge=10)
    chart_sessions: int = Field(160, ge=40)
    enabled: bool = True

    @model_validator(mode="after")
    def _check(self) -> VcpScreenConfig:
        if not self.sma_short < self.sma_mid < self.sma_long:
            raise ValueError("debe cumplirse sma_short < sma_mid < sma_long")
        if self.max_last_depth_pct > self.max_first_depth_pct:
            raise ValueError("max_last_depth_pct no puede superar max_first_depth_pct")
        if self.min_contractions > self.max_contractions or self.base_min_sessions >= self.base_max_sessions:
            raise ValueError("revisa min/max_contractions y base_min/max_sessions")
        return self


class ProfileConfig(_Strict):
    """Informe con nombre sobre un subconjunto de activos. Varios perfiles comparten datos, búsquedas y análisis."""

    title: str | None = Field(None, description="Subtítulo del informe; por defecto el nombre del perfil")
    description: str = ""
    assets: list[str] | Literal["all"] = Field("all", description="Ids de activo o 'all' (todos los habilitados)")


class AppConfig(_Strict):
    report: ReportConfig = ReportConfig()
    rules: RulesConfig = RulesConfig()
    data: DataConfig = DataConfig()
    research: ResearchConfig = ResearchConfig()
    llm: LLMConfig = LLMConfig()
    defaults: DefaultsConfig = DefaultsConfig()
    assets: list[AssetConfig] = Field(min_length=1)
    profiles: dict[str, ProfileConfig] = Field(default_factory=dict)
    strategies: dict[str, TrendStrategyConfig] = Field(default_factory=dict)
    regime_strategies: dict[str, RegimeStrategyConfig] = Field(default_factory=dict)
    vcp_screen: VcpScreenConfig | None = None

    @field_validator("assets")
    @classmethod
    def _unique_ids(cls, assets: list[AssetConfig]) -> list[AssetConfig]:
        ids = [a.id for a in assets]
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        if duplicates:
            raise ValueError(f"ids de activo duplicados: {duplicates}")
        return assets

    @model_validator(mode="after")
    def _check_profiles(self) -> AppConfig:
        known = {a.id for a in self.assets}
        for name, profile in self.profiles.items():
            if not re.fullmatch(r"[a-z0-9_]+", name):
                raise ValueError(f"nombre de perfil no válido: {name!r} (minúsculas, números y _)")
            if profile.assets == "all":
                continue
            if not profile.assets:
                raise ValueError(f"el perfil {name!r} no tiene activos")
            unknown = [i for i in profile.assets if i not in known]
            if unknown:
                raise ValueError(f"el perfil {name!r} usa activos desconocidos: {unknown}")
        for name, strategy in self.strategies.items():
            if not re.fullmatch(r"[a-z0-9_]+", name):
                raise ValueError(f"nombre de estrategia no válido: {name!r} (minúsculas, números y _)")
            if strategy.asset_id and strategy.asset_id not in known:
                raise ValueError(f"la estrategia {name!r} usa un activo desconocido: {strategy.asset_id!r}")
            if strategy.currency != self.report.currency:
                raise ValueError(f"la estrategia {name!r} cotiza en {strategy.currency}; debe coincidir con report.currency ({self.report.currency})")
        for name, regime in self.regime_strategies.items():
            if name in self.strategies or not re.fullmatch(r"[a-z0-9_]+", name):
                raise ValueError(f"nombre de estrategia de régimen no válido o repetido: {name!r}")
            if regime.asset_id and regime.asset_id not in known:
                raise ValueError(f"la estrategia {name!r} usa un activo desconocido: {regime.asset_id!r}")
        return self

    def strategies_for(self, asset_ids: list[str] | None) -> dict[str, TrendStrategyConfig]:
        """Estrategias habilitadas que acompañan a esos activos (o todas si `asset_ids` es None)."""
        return {n: s for n, s in self.strategies.items()
                if s.enabled and (asset_ids is None or s.asset_id is None or s.asset_id in asset_ids)}

    def benchmark_for(self, asset: AssetConfig) -> str:
        return asset.benchmark_ticker or self.defaults.benchmark_ticker

    def select_assets(self, ids: list[str] | None) -> list[AssetConfig]:
        """Activos habilitados, opcionalmente filtrados por id (en el orden de la config)."""
        if not ids:
            return [a for a in self.assets if a.enabled]
        known = {a.id for a in self.assets}
        unknown = [i for i in ids if i not in known]
        if unknown:
            raise ValueError(f"activos desconocidos: {unknown}. Disponibles: {sorted(known)}")
        return [a for a in self.assets if a.id in ids]

    def resolve_profiles(self, names: list[str]) -> dict[str, list[str]]:
        """Ids de activo de cada perfil pedido, en el orden de la config."""
        unknown = [n for n in names if n not in self.profiles]
        if unknown:
            raise ValueError(f"perfiles desconocidos: {unknown}. Disponibles: {sorted(self.profiles)}")
        resolved = {}
        for name in names:
            ids = self.profiles[name].assets
            resolved[name] = [a.id for a in self.select_assets(None if ids == "all" else ids)]
        return resolved
