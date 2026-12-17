# modules/grid_analyst/__manifest__.py
{
    "name": "Grid Analyst",
    "version": "0.5.9.1",
    "description": "Calculation layer: a chain of trading channels in PNL and parameter sets for grid.",
    "author": "sergson",
    "license": "GPL-3.0",
    "depends": ["collector"],
    "keywords": ["grid", "analyst", "channel", "pnl"],
    "bot_model": "grid_analyst.bot",
    "type_model": "grid_analyst.type"
}
