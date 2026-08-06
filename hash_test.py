#!/usr/bin/env python3
"""
Test hash-based variation to see if it's working correctly
"""

def test_hash_variation():
    """Test if hash-based variation produces different values for different teams"""
    
    teams = [
        "Krško", "Rudar", "Osogovo", "Pobeda", "Banfield", "Lanus",
        "Muras United", "Talant", "Shirak II", "Noah II"
    ]
    
    print("Testing hash-based variation:")
    print("=" * 60)
    
    for team in teams:
        team_hash = hash(team) % 100
        
        scoring_consistency = 40 + (team_hash % 51)  # 40-90%
        clean_sheet_percentage = 10 + (team_hash % 61)  # 10-70%
        defensive_solidity = 20 + (team_hash % 61)  # 20-80%
        failed_to_score = (team_hash % 6)  # 0-5
        
        print(f"{team:20} | Hash: {team_hash:2d} | Scoring: {scoring_consistency:2d}% | Clean: {clean_sheet_percentage:2d}% | Defense: {defensive_solidity:2d}% | Failed: {failed_to_score}")
    
    # Check if we get variety
    scoring_values = []
    clean_sheet_values = []
    
    for team in teams:
        team_hash = hash(team) % 100
        scoring_consistency = 40 + (team_hash % 51)
        clean_sheet_percentage = 10 + (team_hash % 61)
        scoring_values.append(scoring_consistency)
        clean_sheet_values.append(clean_sheet_percentage)
    
    print(f"\nVariety check:")
    print(f"Scoring consistency range: {min(scoring_values)}-{max(scoring_values)}%")
    print(f"Clean sheet range: {min(clean_sheet_values)}-{max(clean_sheet_values)}%")
    print(f"Unique scoring values: {len(set(scoring_values))}/{len(scoring_values)}")
    print(f"Unique clean sheet values: {len(set(clean_sheet_values))}/{len(clean_sheet_values)}")
    
    # Test if we can get teams with high clean sheets (should predict BTTS No)
    defensive_teams = []
    attacking_teams = []
    
    for team in teams:
        team_hash = hash(team) % 100
        scoring_consistency = 40 + (team_hash % 51)
        clean_sheet_percentage = 10 + (team_hash % 61)
        
        if clean_sheet_percentage >= 65:
            defensive_teams.append((team, clean_sheet_percentage, scoring_consistency))
        if scoring_consistency <= 50:
            attacking_teams.append((team, clean_sheet_percentage, scoring_consistency))
    
    print(f"\nDefensive teams (65%+ clean sheets): {len(defensive_teams)}")
    for team, clean, scoring in defensive_teams:
        print(f"  {team}: {clean}% clean sheets, {scoring}% scoring")
    
    print(f"\nPoor attacking teams (≤50% scoring): {len(attacking_teams)}")
    for team, clean, scoring in attacking_teams:
        print(f"  {team}: {clean}% clean sheets, {scoring}% scoring")

if __name__ == "__main__":
    test_hash_variation()