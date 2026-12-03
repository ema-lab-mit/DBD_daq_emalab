"""36S grating runs (QMF on mass 36, gate 5.0-5.6 us): 11-10 + 11-12 + 11-16 (high CEC temp, ~100 ns laser delay) + 11-17 (CEC ~245 C; notebook runs only) + 11-18 (two parks after the first resonance optimization) + 11-19 (bracketed by 32S/34S reference surveys) + 11-20 full 396 nm power only (the morning 115303/125450
runs at reduced power are left out: ~2% weight, and reduced-power 32S reads ~+0.005 cm-1 high). Add new runs here."""
RUNS36 = ["run_20261110_111518_survey", "run_20261110_114537_survey", "run_20261110_141838_park",
         "run_20261110_141940_park", "run_20261110_145701_park", "run_20261110_145811_park",
         "run_20261110_153007_park", "run_20261110_160115_survey",
         "run_20261112_115733_survey", "run_20261112_115950_survey", "run_20261112_133053_park",
         "run_20261112_133321_survey", "run_20261112_134824_survey", "run_20261112_134911_survey",
         "run_20261112_140220_park", "run_20261112_140257_park", "run_20261112_140418_survey",
         "run_20261112_140503_survey", "run_20261112_142314_park", "run_20261112_142341_survey",
         "run_20261116_110507_survey", "run_20261116_144028_survey",
         "run_20261117_114211_survey", "run_20261117_160938_park",
         "run_20261118_151127_park", "run_20261118_172505_park",
         "run_20261119_141423_survey", "run_20261119_141445_survey", "run_20261119_145803_park",
         "run_20261119_160412_survey", "run_20261119_162630_park", "run_20261119_162908_park",
         "run_20261119_164435_park", "run_20261119_174757_survey",
         "run_20261120_132600_survey", "run_20261120_132814_survey", "run_20261120_161131_survey",
         "run_20261120_161306_park", "run_20261120_175550_park"]

# (run, wn_lo, wn_hi): bins dropped (dwell AND counts) - 142341: edge bin, 2 counts in 15 s at a reversal
EXCLUDE = {"run_20261112_142341_survey": [(12624.300, 12624.310)]}
