# NDAKUBET - Football Betting Predictions Platform

## Overview
NDAKUBET is a comprehensive, AI-powered football betting analysis platform that delivers high-confidence, data-rich predictions for upcoming matches. Built with React, FastAPI, and MongoDB, it leverages advanced algorithms and multi-factor intelligence to provide valuable pre-match and halftime betting opportunities.

## Features

### 🎯 Core Functionality
- **Daily Top 15 Predictions**: Curated list of the best betting opportunities each day
- **Multi-Market Analysis**: Predictions across 5+ betting markets
  - Match Result (1X2)
  - Over/Under Goals (2.5)
  - Both Teams to Score (BTTS)
  - Double Chance
  - Correct Score
  
- **Halftime Predictions**: Specialized predictions for first-half markets
  - HT Result (1X2)
  - HT Over/Under 0.5 Goals
  - HT Both Teams to Score

- **Accuracy Tracking**: Historical performance metrics
  - Overall accuracy rate
  - Accuracy by market type
  - Accuracy by risk level

### 📊 Prediction Algorithm
Our comprehensive prediction engine analyzes:
- **Team Form**: Last 5-10 matches, wins/draws/losses, goal metrics
- **Head-to-Head Records**: Historical matchups and patterns
- **Home/Away Performance**: Location-based performance differentials
- **Expected Goals (xG)**: Statistical goal probability
- **Form Differential**: Comparative team strength analysis
- **Risk Assessment**: Low/Medium/High risk categorization
- **Confidence Scoring**: 0-100% confidence ratings

### 🎨 User Interface
- Modern, data-rich dashboard with glass-morphism effects
- Professional color scheme (deep navy, electric blue, gold accents)
- Real-time confidence meters and risk indicators
- Responsive design for all devices
- Smooth animations and transitions

## Quick Start

### Access the Application
The application is already running and accessible at your preview URL.

### Sample Data
The platform comes pre-loaded with 15 sample matches from top European leagues:
- Premier League (England)
- La Liga (Spain)
- Bundesliga (Germany)
- Serie A (Italy)
- Ligue 1 (France)

### Using Real Data (Optional)
To integrate real football data from API-Football:
1. Get a free API key from [RapidAPI API-Football](https://rapidapi.com/api-sports/api/api-football) (100 requests/day free)
2. Add to `/app/backend/.env`: `RAPIDAPI_KEY="your-key-here"`
3. Restart backend: `sudo supervisorctl restart backend`
4. Call POST `/api/sync/fixtures` to fetch live matches

## API Endpoints

### Core Endpoints
- `GET /api/` - Health check
- `GET /api/matches/today` - Get today's matches
- `GET /api/predictions/top15` - Top 15 daily predictions
- `GET /api/predictions/{match_id}` - Full match analysis
- `GET /api/halftime/{match_id}` - Halftime predictions
- `GET /api/accuracy/stats` - Historical accuracy stats
- `POST /api/sync/fixtures` - Sync real fixtures (requires API key)

## Pages

### Home Dashboard
- View top 15 match predictions
- Quick stats: total predictions, avg confidence, high confidence picks
- Interactive match cards with top 3 predictions
- Click any match for detailed analysis

### Match Details
- Complete prediction breakdown across all markets
- Team form analysis with recent results
- Head-to-head statistics
- Risk levels and confidence scores
- Detailed rationale for each prediction

### Halftime Predictions
- Select any match to view halftime predictions
- HT Result (1X2)
- HT Over/Under 0.5 goals
- HT Both Teams to Score
- Specialized first-half analysis

### Accuracy Statistics
- Overall prediction accuracy
- Performance by market type (1X2, O/U, BTTS, etc.)
- Performance by risk level (Low, Medium, High)
- Total predictions tracked

## Tech Stack

**Backend**: FastAPI, MongoDB, Motor, Pydantic
**Frontend**: React 19, React Router, Axios, Shadcn/UI, Tailwind CSS
**Database**: MongoDB with async operations

## Prediction Algorithm

### Multi-Factor Analysis
The algorithm considers:
1. **Team Form** (Last 5 matches)
   - Wins, draws, losses
   - Goals scored/conceded
   - Form points (W=3, D=1, L=0)

2. **Form Differential**
   - Home team points - Away team points
   - Key indicator for match result prediction

3. **Expected Goals (xG)**
   - Average goals per match
   - Combined xG for O/U predictions

4. **Head-to-Head Stats**
   - Last 5 meetings
   - BTTS rate
   - Average goals per match

5. **Risk Assessment**
   - Low Risk: 70%+ confidence
   - Medium Risk: 60-70% confidence
   - High Risk: <60% confidence

### Market-Specific Logic

**1X2 (Match Result)**
- Form diff > 3 → Home Win (75%+)
- Form diff < -3 → Away Win (75%+)
- Form diff ±1 → Draw (60%+)

**Over/Under 2.5**
- Expected goals > 2.5 → Over
- Expected goals < 2.5 → Under

**BTTS**
- Both teams avg > 0.8 goals → Yes
- H2H BTTS rate > 50% → Yes

**Correct Score**
- Most probable based on result + xG
- Higher risk, lower confidence

## Environment Configuration

### Backend (.env)
```
MONGO_URL="mongodb://localhost:27017"
DB_NAME="test_database"
CORS_ORIGINS="*"
RAPIDAPI_KEY=""  # Optional for real data
```

### Frontend (.env)
```
REACT_APP_BACKEND_URL=<your-preview-url>
WDS_SOCKET_PORT=443
```

## Design System

### Color Palette
- Background: Dark gradient (#0a0e27 → #1a1f3a → #0f1629)
- Primary: Blue (#3b82f6)
- Secondary: Purple (#8b5cf6)
- Success: Green (#22c55e)
- Warning: Yellow (#fbbf24)
- Error: Red (#ef4444)

### Typography
- Headings: Space Grotesk
- Body: Inter

## Performance Features
- API response caching
- Lazy loading
- Optimized database queries
- Real-time updates
- Responsive design

## Disclaimer
⚠️ **Predictions are for informational purposes only. Please gamble responsibly.**

## Future Enhancements
- Real-time live scores
- User accounts & personalized picks
- Betting odds integration
- Mobile app
- Advanced filters
- AI chatbot for reasoning

---

**NDAKUBET** - Advanced football predictions powered by AI and data analytics

© 2025 NDAKUBET. MIT License.
