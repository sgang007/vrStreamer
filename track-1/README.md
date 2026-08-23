# CloudLaunch Studio

Simplify cloud deployment for indie developers and freelancers. CloudLaunch Studio streamlines complex, costly cloud workflows into an intuitive, affordable platform.

## Quick Start

### Prerequisites
- Docker & Docker Compose
- Node.js 18+
- Python 3.10+

### Setup

1. **Clone and install dependencies:**
   ```bash
   # Backend
   cd backend
   pip install -r requirements.txt
   
   # Frontend
   cd ../frontend
   npm install
   ```

2. **Configure environment:**
   ```bash
   cp .env.example .env
   # Edit .env with your settings
   ```

3. **Start the database:**
   ```bash
   docker-compose -f docker-compose.db.yml up -d
   ```

4. **Run the development stack:**
   ```bash
   ./scripts/dev.sh
   ```
   This starts:
   - **Frontend:** http://localhost:5173 (React + Vite)
   - **Backend:** http://localhost:8000 (FastAPI)
   - **Database:** PostgreSQL on localhost:5432

### Database

See [DB_README.md](./DB_README.md) for schema, migrations, and seeding details.

## Project Structure

```
.
├── frontend/          # React + Vite UI
├── backend/           # FastAPI server
├── design/            # UI mockups and user journeys
├── scripts/           # Development utilities
└── docker-compose.db.yml  # PostgreSQL container config
```

## Development

- **Backend tests:** `cd backend && pytest`
- **Frontend dev:** `cd frontend && npm run dev`
- **Backend dev:** `cd backend && uvicorn app.main:app --reload`

## Tech Stack

- **Frontend:** React 18, Vite, JavaScript
- **Backend:** FastAPI, Python 3.10+
- **Database:** PostgreSQL 14+
- **Deployment:** Docker & Docker Compose

## License

MIT
