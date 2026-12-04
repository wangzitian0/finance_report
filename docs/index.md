# Finance Report Documentation
Welcome to the **Finance Report** documentation — your comprehensive guide to building and using a personal financial management system with double-entry bookkeeping and bank reconciliation.
## 🎯 Project Vision
Read the North Star goals and decision criteria before deep technical work: - [Project Vision](target.md) - [Project status and live Quality Board](https://github.com/wangzitian0/finance_report/blob/main/README.md)
## 📖 Documentation Guide
This documentation is organized into four main sections to help you find what you need quickly: <div class="grid cards" markdown> -   :material-book-open-page-variant:{ .lg .middle } __User Guide__ Learn how to use Finance Report for daily financial management [:octicons-arrow-right-24: Start here](user-guide/getting-started.md) -   :material-api:{ .lg .middle } __Generated References__
    Generated API and database contract inventories [:octicons-arrow-right-24: View references](reference/api-overview.md) -   :material-file-document-multiple:{ .lg .middle } __Technical Documentation__ Architecture, design decisions, and implementation details [:octicons-arrow-right-24: Package Specs & Bounded Contexts](../common/readme.md)
-   :material-hammer-wrench:{ .lg .middle } __Development Guide__ Setup development environment and contribute to the project [:octicons-arrow-right-24: Project Overview](project/README.md) </div>
## 🚀 Quick Start
New to Finance Report? Follow these steps: <div class="grid cards" markdown> -   :material-rocket-launch:{ .lg .middle } __Getting Started__ Set up your account and start tracking finances in minutes [:octicons-arrow-right-24: Quick start](user-guide/getting-started.md) -   :material-bank:{ .lg .middle } __Account Management__ Create and organize accounts using the Chart of Accounts
    [:octicons-arrow-right-24: Learn more](user-guide/accounts.md) -   :material-book-open-variant:{ .lg .middle } __Journal Entries__ Record transactions with double-entry bookkeeping [:octicons-arrow-right-24: View guide](user-guide/journal-entries.md) -   :material-sync:{ .lg .middle } __Bank Reconciliation__ Match bank statements with your records automatically
    [:octicons-arrow-right-24: Reconcile](user-guide/reconciliation.md) </div>
## 🌟 Key Features
Feature status and proof live in the root [README](https://github.com/wangzitian0/finance_report/blob/main/README.md) and bounded-context package specs. This page only provides navigation: | Feature | Entry point |
|---------|-------------|
| **Double-Entry Bookkeeping** | [Ledger Spec](../common/ledger/readme.md) | | **Statement Import** | [Extraction Spec](../common/extraction/readme.md) | | **Reconciliation** | [Reconciliation Spec](../common/reconciliation/readme.md) | | **Reports & Visualization** | [Reporting Spec](../common/reporting/readme.md) |
| **AI Advisor** | [Advisor Spec](../common/advisor/readme.md) | | **Portfolio Management** | [Portfolio Spec](../common/portfolio/readme.md) |
## 📚 Documentation Structure
This documentation site is organized as follows:
### User Guide
Step-by-step guides for end users: - [Getting Started](user-guide/getting-started.md) — Setup and first steps - [Account Management](user-guide/accounts.md) — Creating and managing accounts - [Journal Entries](user-guide/journal-entries.md) — Recording transactions - [Bank Reconciliation](user-guide/reconciliation.md) — Matching bank statements - [Reports & Dashboards](user-guide/reports.md) — Financial reporting
- [AI Advisor](user-guide/ai-advisor.md) — Using the AI financial advisor
### Generated References
Generated implementation inventories: - [Generated Contract References](reference/api-overview.md) — API and DB contract ownership - [Generated API Reference](reference/api.md) — OpenAPI-derived endpoint inventory - [Generated DB Schema Reference](reference/db-schema.md) — SQLAlchemy-derived table, enum, index, constraint, and FK inventory - [Runtime Swagger UI](https://report.zitian.party/api/docs) — Full field-level contract
### Technical Documentation (SSOT)
Rationale docs with links to code owners, generated references, and proof tests: - [Bounded-Context Package Specs](../common/readme.md) — Overview of domain packages and layering - [User Cases SSOT](reference/user-cases.md) — 50 canonical User Cases across 11 Domains - [Ledger (double-entry) model](../common/ledger/readme.md) — Double-entry bookkeeping rules - [Reconciliation Engine](../common/reconciliation/readme.md) — Matching algorithms
- [Statement Extraction](../common/extraction/readme.md) — AI parsing pipeline - [Reporting](../common/reporting/readme.md) — Report generation logic - [AI Advisor](../common/llm/readme.md) — AI advisor implementation - [Database Schema](../common/meta/schema.md) — Data-layer rules and migration guardrails - [Development Guide](../common/meta/development.md) — Development environment setup
### Development & Project Management
Project tracking and development guides:
- [Project Overview](project/README.md) — Domain package index and governance links
## 🏗️ System Architecture
```mermaid graph TB  subgraph Frontend["Frontend (Next.js 15)"]  UI[React UI]  TQ[TanStack Query]  end  subgraph Backend["Backend (FastAPI)"]  API[REST API]  SVC[Services Layer]  DB[(PostgreSQL)]  end  subgraph AI["AI Services"]  Provider[Configured AI Provider]  end  UI --> TQ --> API  API --> SVC --> DB  SVC --> Provider ``` For detailed architecture documentation, see bounded-context documentation in [common/](../common/readme.md) and [common/meta/readme.md](../common/meta/readme.md).
## 🔗 Quick Links
- **Live Application**: [report.zitian.party](https://report.zitian.party) - **API Documentation**: [report.zitian.party/api/docs](https://report.zitian.party/api/docs) - **GitHub Repository**: [github.com/wangzitian0/finance_report](https://github.com/wangzitian0/finance_report) - **Report Issues**: [GitHub Issues](https://github.com/wangzitian0/finance_report/issues)
## 🤝 Contributing
Interested in contributing? Check out: - [Development Guide](../common/meta/development.md) — Setup your development environment - [Project Overview](project/README.md) — Understand the Domain and User Case structure
## 📄 License
MIT License — See repository for details.
