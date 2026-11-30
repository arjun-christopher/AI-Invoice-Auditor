# Documentation Index

Navigation directory for all feature guides, architecture diagrams, and reference specifications in `docs/`. For quick-start setup, Docker commands, and project overview, see the root [README.md](../README.md).

---

## 1. Feature Guides (`docs/features/`)

### Core Invoice Processing Pipeline
| Guide | Focus Area | Paired Tests & Logs |
|---|---|---|
| [Monitor, Checksum, Metadata & Deduplication](features/monitor_and_ingestion.md) | `watcher.py`, `files.py` (BLAKE3 & atomic archive), `metadata.py`, `workflows/ingestion/` | [test_monitor.py](../tests/unit/test_monitor.py) ([.log](../tests/unit/test_monitor.log)), [test_units.py](../tests/unit/test_units.py) ([.log](../tests/unit/test_units.log)) |
| [Invoice Extraction (PDF, DOCX, PNG & OCR)](features/extraction.md) | `extraction.py` — `pdfplumber`, per-page Tesseract OCR fallback, mixed PDFs, `python-docx` tables, PNG OCR | [test_extraction.py](../tests/unit/test_extraction.py) ([.log](../tests/unit/test_extraction.log)) |
| [Language Detection & Translation](features/language_and_translation.md) | `language.py` (`langdetect`, noise stripping, hints) & `translation.py` (page-by-page Bedrock, dropped-number penalty) | [test_language_and_translation.py](../tests/unit/test_language_and_translation.py) ([.log](../tests/unit/test_language_and_translation.log)) |
| [Structuring Extracted Invoice Data](features/structuring.md) | `coerce.py`, `parsing.py` (`invalid_fields`, deterministic fallbacks), strict `domain.py` Pydantic models | [test_structuring.py](../tests/unit/test_structuring.py) ([.log](../tests/unit/test_structuring.log)) |
| [Data & Business Validation](features/validation.md) | `rules.yaml`, `pipeline.yaml`, `rules.py`, `validation_llm.py`, `data_validation.py`, `business_validation.py`, `erp_client.py` | [test_data_validation.py](../tests/unit/test_data_validation.py) ([.log](../tests/unit/test_data_validation.log)), [test_business_validation.py](../tests/unit/test_business_validation.py) ([.log](../tests/unit/test_business_validation.log)) |
| [Audit Reporting & HTML/PDF Delivery](features/reporting_and_html_ui.md) | `reporting.py` & `report_pdf.py` (policy, JSON, LLM/fallback summary, XSS-safe HTML5 & monochrome PDF 1.4, `review`/`document` views, atomic writes) → Agent API → Streamlit `st.iframe` | [test_reporting.py](../tests/unit/test_reporting.py) ([.log](../tests/unit/test_reporting.log)), [test_agent_api.py](../tests/unit/test_agent_api.py), [test_streamlit_ui.py](../tests/unit/test_streamlit_ui.py), [test_services_live.py](../tests/integration/test_services_live.py) |
| [Human-in-the-Loop (HITL), Corrections & Revalidation](features/hitl_and_revalidation.md) | Immutable `corrections.py`, LangGraph `interrupt()`/`Command(resume=...)`, 3-cycle cap, `revalidate()`, `invoice_lock` | [test_hitl_and_revalidation.py](../tests/unit/test_hitl_and_revalidation.py) ([.log](../tests/unit/test_hitl_and_revalidation.log)), [test_graph_wiring.py](../tests/integration/test_graph_wiring.py) ([.log](../tests/integration/test_graph_wiring.log)) |
| [RAG & Natural-Language Q&A Pipeline](features/rag_and_query_pipeline.md) | All 7 Q&A sub-agents: Contextual Chunking, Query Router, Guarded Text-to-SQL + Hybrid SQL Context Injection, Hybrid RRF Retrieval + Auto Entity Filtering, Score-Gated Reranking, Grounded Generation, RAGAS Reflection + Rewriter | [test_rag_agents.py](../tests/unit/test_rag_agents.py) ([.log](../tests/unit/test_rag_agents.log)), [test_graph_wiring.py](../tests/integration/test_graph_wiring.py) |

### AI Governance, Orchestration & Agent API
| Guide | Focus Area | Paired Tests & Logs |
|---|---|---|
| [Agent Personas & Prompt Templates](features/personas.md) | All 11 YAML specialist personas (`config/personas/*.yaml`), prompt-injection isolation, Jinja2 templates (`prompts/*.md`) | [test_personas.py](../tests/unit/test_personas.py), [test_agent_personas.py](../tests/unit/test_agent_personas.py), [test_persona_pipeline.py](../tests/integration/test_persona_pipeline.py) |
| [LiteLLM Multi-Model Routing & Failover](features/llm_routing.md) | `integrations/llm.py` task tiers, cascading failover, shared cooldowns, strict vs. eval embeddings | [test_llm_routing.py](../tests/unit/test_llm_routing.py) ([.log](../tests/unit/test_llm_routing.log)) |
| [LangGraph Orchestration & Checkpointing](features/langgraph_orchestration.md) | `main_graph.py`, 4 compiled subgraphs, JSON-safe `state.py`, `@guarded` `common.py`, `runner.py`, `PostgresSaver` | [test_graph_wiring.py](../tests/integration/test_graph_wiring.py), [test_postgres_live.py](../tests/integration/test_postgres_live.py) |
| [Agent FastAPI Service & Runtime Config](features/agent_api_and_config.md) | `main.py` 7-step fail-fast startup & HTTP middleware, `config.py`, `logging.json` & `logging_utils.py`, `health.py`, all 16 REST routes & security guards | [test_agent_api.py](../tests/unit/test_agent_api.py) ([.log](../tests/unit/test_agent_api.log)), [test_services_live.py](../tests/integration/test_services_live.py) ([.log](../tests/integration/test_services_live.log)) |
| [Logging & Real-Time Observability](features/logging_and_observability.md) | Automatic real-time logging on `docker compose up` via `integrations/log_collector.py` (+ optional `scripts/log_collector.py` CLI) writing datetime files to `logs/{system,docker,agent,mock-erp,streamlit,redis,postgres,qdrant}/` | [test_log_collector.py](../tests/unit/test_log_collector.py) ([.log](../tests/unit/test_log_collector.log)) |
| [Feature Choices, Rationale & Enhancements](features/feature_choices_and_enhancements.md) | Architectural trade-offs, design rationale vs. alternatives, and extraction/RAG accuracy enhancements | — |

### Microservices, Data Stores & Containerization
| Guide | Focus Area | Paired Tests & Logs |
|---|---|---|
| [Mock-ERP Service & Master Data](features/mock_erp.md) | `mock_erp/{main,db,models}.py`, `data/ERP_mockdata/*.json`, HTTP boundary & normalized lookups | [test_mock_erp.py](../tests/unit/test_mock_erp.py) ([.log](../tests/unit/test_mock_erp.log)), [test_mock_erp_live.py](../tests/integration/test_mock_erp_live.py) ([.log](../tests/integration/test_mock_erp_live.log)) |
| [Streamlit Human-in-the-Loop Dashboard](features/streamlit_ui.md) | All 4 pages (`Dashboard`, `1_Review`, `2_Documents`, `3_Audit_Assistant`) & `lib/{api,db,views}.py` | [test_streamlit_ui.py](../tests/unit/test_streamlit_ui.py) ([.log](../tests/unit/test_streamlit_ui.log)), [test_services_live.py](../tests/integration/test_services_live.py) |
| [Dashboard Audit Summary — Status Reference](features/pipeline_status_overview.md) | All 6 KPI statuses (`awaiting_review`, `approved`, `rejected`, `auto_rejected`, `validation_error`, `failed`), transitions & recovery | [test_hitl_and_revalidation.py](../tests/unit/test_hitl_and_revalidation.py), [test_streamlit_ui.py](../tests/unit/test_streamlit_ui.py) |
| [PostgreSQL 16 Database Architecture](features/postgres.md) | All 5 `initdb` scripts, 3 schemas (`agent`, `erp`, `audit`), 3 least-privilege roles, append-only triggers, `pool.py`, `repositories.py`, `locks.py` | [test_postgres_schema.py](../tests/unit/test_postgres_schema.py) ([.log](../tests/unit/test_postgres_schema.log)), [test_postgres_live.py](../tests/integration/test_postgres_live.py) ([.log](../tests/integration/test_postgres_live.log)) |
| [Redis 7 Ephemeral Answer Cache](features/redis_cache.md) | `cache.py` SHA-256 keys (`rag:answer:*` & `llm:*`), `rag:generation` invalidation, TTL expiry, no-volume LRU config | [test_redis_cache.py](../tests/unit/test_redis_cache.py) ([.log](../tests/unit/test_redis_cache.log)), [test_redis_live.py](../tests/integration/test_redis_live.py) ([.log](../tests/integration/test_redis_live.log)) |
| [Qdrant Vector Store](features/qdrant_vector_store.md) | `vector_store.py` hybrid dense cosine + sparse BM25/IDF RRF collection, `EMBEDDING_DIM` guard, 10 keyword indexes, rebuild from Postgres | [test_qdrant_store.py](../tests/unit/test_qdrant_store.py) ([.log](../tests/unit/test_qdrant_store.log)), [test_qdrant_live.py](../tests/integration/test_qdrant_live.py) ([.log](../tests/integration/test_qdrant_live.log)) |
| [Docker Containerization & Image Build Layers](features/docker_and_image_builds.md) | All 6 Compose services, security/persistence checks, and layer-by-layer build architecture for `agent`, `mock-erp`, and `streamlit-ui` | [test_docker_containerization.py](../tests/integration/test_docker_containerization.py) ([.log](../tests/integration/test_docker_containerization.log)) |

---

## 2. Architecture & Workflow Diagrams (`docs/diagrams/`)

| Diagram | Vector Image | Mermaid Source |
|---|---|---|
| **High-Level System Architecture** | [high_level_architecture.svg](diagrams/high_level_architecture.svg) | [high_level_architecture.mmd](diagrams/high_level_architecture.mmd) |
| **LangGraph Orchestration (Main Graph + 4 Subgraphs)** | [langgraph.svg](diagrams/langgraph.svg) | [langgraph.mmd](diagrams/langgraph.mmd) |

---

## 3. Reference Specification (`docs/reference/`)

- **[Project Specification](reference/project_specification.md)** — Functional requirements, service boundaries, data placement, and containerization verification criteria.
