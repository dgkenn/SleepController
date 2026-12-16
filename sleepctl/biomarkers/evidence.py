"""The literature behind each marker.

Every reference with ``verified: True`` was checked against PubMed (title, first author, journal,
year, PMID and DOI as PubMed lists them, and the finding against the abstract) on 2026-12-16.
References that could not be checked there (vendor white papers, guidelines outside PubMed) are
kept with ``verified: False`` and no identifiers rather than with invented details.

Findings are paraphrased from the abstracts and concern populations (often older adults or
patients); they say why a marker is worth tracking, not what any one person's value means.
"""

from __future__ import annotations

from typing import Dict, List

REFS: Dict[str, dict] = {
    "bauer2006": {
        "citation": "Bauer A, et al. Deceleration capacity of heart rate as a predictor of "
                    "mortality after myocardial infarction: cohort study. Lancet. 2006;367:1674-81.",
        "pmid": "16714188", "doi": "10.1016/S0140-6736(06)68735-7", "verified": True,
        "finding": "Phase-rectified deceleration capacity from 24-h Holter predicted mortality "
                   "after MI better than LVEF and SDNN (AUC 0.80 vs 0.67/0.69 in London; 0.74 vs "
                   "0.60/0.64 in Oulu)."},
    "costa2017": {
        "citation": "Costa MD, Davis RB, Goldberger AL. Heart rate fragmentation: a new approach "
                    "to the analysis of cardiac interbeat interval dynamics. Front Physiol. "
                    "2017;8:255.",
        "pmid": "28536533", "doi": "10.3389/fphys.2017.00255", "verified": True,
        "finding": "Introduced PIP, IALS, PSS and PAS; fragmentation rose with age in healthy "
                   "people, was higher in coronary artery disease, and separated the groups "
                   "better than short-term HRV, sample entropy and DFA alpha1."},
    "costa2018": {
        "citation": "Costa MD, et al. Heart rate fragmentation as a novel biomarker of adverse "
                    "cardiovascular events: the Multi-Ethnic Study of Atherosclerosis. Front "
                    "Physiol. 2018;9:1117.",
        "pmid": "30233384", "doi": "10.3389/fphys.2018.01117", "verified": True,
        "finding": "In 1963 MESA participants (sleep-study ECG), higher fragmentation predicted "
                   "incident cardiovascular events (HR 1.43) and CV death (HR 1.65) after "
                   "adjustment; traditional HRV and DFA indices did not."},
    "peng1995": {
        "citation": "Peng CK, Havlin S, Stanley HE, Goldberger AL. Quantification of scaling "
                    "exponents and crossover phenomena in nonstationary heartbeat time series. "
                    "Chaos. 1995;5:82-7.",
        "pmid": "11538314", "doi": "10.1063/1.166141", "verified": True,
        "finding": "Described detrended fluctuation analysis and the crossover between short- "
                   "and long-range scaling exponents of heartbeat series."},
    "huikuri2000": {
        "citation": "Huikuri HV, et al. Fractal correlation properties of R-R interval dynamics "
                    "and mortality in patients with depressed left ventricular function after an "
                    "acute myocardial infarction. Circulation. 2000;101:47-53.",
        "pmid": "10618303", "doi": "10.1161/01.cir.101.1.47", "verified": True,
        "finding": "In 446 post-MI patients with EF <= 35 %, reduced short-term exponent alpha1 "
                   "(< 0.75) was the strongest HRV predictor of all-cause mortality (RR 3.0)."},
    "plews2012": {
        "citation": "Plews DJ, et al. Heart rate variability in elite triathletes, is variation "
                    "in variability the key to effective training? A case comparison. Eur J Appl "
                    "Physiol. 2012;112:3729-41.",
        "pmid": "22367011", "doi": "10.1007/s00421-012-2354-4", "verified": True,
        "finding": "In a two-athlete case comparison the coefficient of variation of daily "
                   "Ln rMSSD shifted as one athlete progressed to non-functional over-reaching "
                   "while staying stable in the control; day-to-day variation as a monitoring "
                   "signal."},
    "plews2013": {
        "citation": "Plews DJ, Laursen PB, Stanley J, Kilding AE, Buchheit M. Training "
                    "adaptation and heart rate variability in elite endurance athletes: opening "
                    "the door to effective monitoring. Sports Med. 2013;43:773-81.",
        "pmid": "23852425", "doi": "10.1007/s40279-013-0071-8", "verified": True,
        "finding": "Review: use rolling averages and the CV of Ln rMSSD rather than single-day "
                   "values; interpretation is individual."},
    "trinder2001": {
        "citation": "Trinder J, et al. Autonomic activity during human sleep as a function of "
                    "time and sleep stage. J Sleep Res. 2001;10:253-64.",
        "pmid": "11903855", "doi": "10.1046/j.1365-2869.2001.00263.x", "verified": True,
        "finding": "During NREM sleep autonomic balance shifts to parasympathetic dominance; "
                   "during REM it is similar to wakefulness."},
    "bendov2007": {
        "citation": "Ben-Dov IZ, et al. Blunted heart rate dip during sleep and all-cause "
                    "mortality. Arch Intern Med. 2007;167:2116-21.",
        "pmid": "17954807", "doi": "10.1001/archinte.167.19.2116", "verified": True,
        "finding": "In 3957 ambulatory-monitoring patients, a blunted sleep heart-rate dip "
                   "(< 10 % non-dipping) was independently associated with all-cause mortality "
                   "(HR 2.67 lowest vs highest decile)."},
    "zhang2016": {
        "citation": "Zhang D, Shen X, Qi X. Resting heart rate and all-cause and cardiovascular "
                    "mortality in the general population: a meta-analysis. CMAJ. "
                    "2016;188:E53-63.",
        "pmid": "26598376", "doi": "10.1503/cmaj.150535", "verified": True,
        "finding": "46 studies, 1.2 M people: each 10 bpm higher resting heart rate carried a "
                   "relative risk of 1.09 for all-cause mortality."},
    "cole1999": {
        "citation": "Cole CR, et al. Heart-rate recovery immediately after exercise as a "
                    "predictor of mortality. N Engl J Med. 1999;341:1351-7.",
        "pmid": "10536127", "doi": "10.1056/NEJM199910283411804", "verified": True,
        "finding": "An abnormal (slow) 1-minute heart-rate recovery after exercise testing "
                   "strongly predicted death (RR 4.0 unadjusted), independent of workload and "
                   "perfusion defects."},
    "mandsager2018": {
        "citation": "Mandsager K, et al. Association of cardiorespiratory fitness with "
                    "long-term mortality among adults undergoing exercise treadmill testing. "
                    "JAMA Netw Open. 2018;1:e183605.",
        "pmid": "30646252", "doi": "10.1001/jamanetworkopen.2018.3605", "verified": True,
        "finding": "In 122 007 patients, risk-adjusted all-cause mortality fell with every "
                   "higher fitness level, with no upper limit of benefit (elite vs low HR 0.20)."},
    "kodama2009": {
        "citation": "Kodama S, et al. Cardiorespiratory fitness as a quantitative predictor of "
                    "all-cause mortality and cardiovascular events in healthy men and women: a "
                    "meta-analysis. JAMA. 2009;301:2024-35.",
        "pmid": "19454641", "doi": "10.1001/jama.2009.681", "verified": True,
        "finding": "Each 1-MET higher maximal aerobic capacity: RR 0.87 for all-cause mortality "
                   "and 0.85 for CHD/CVD events."},
    "thomas2005": {
        "citation": "Thomas RJ, Mietus JE, Peng CK, Goldberger AL. An electrocardiogram-based "
                    "technique to assess cardiopulmonary coupling during sleep. Sleep. "
                    "2005;28:1151-61.",
        "pmid": "16268385", "doi": "10.1093/sleep/28.9.1151", "verified": True,
        "finding": "Coherence x cross-power of the NN series and ECG-derived respiration shows "
                   "NREM sleep switching between high- and low-frequency coupling regimes, which "
                   "track the cyclic alternating pattern (non-CAP = stable sleep) better than "
                   "standard stages."},
    "baumert2019": {
        "citation": "Baumert M, et al. Mean nocturnal respiratory rate predicts cardiovascular "
                    "and all-cause mortality in community-dwelling older men and women. Eur "
                    "Respir J. 2019;54:1802175.",
        "pmid": "31151958", "doi": "10.1183/13993003.02175-2018", "verified": True,
        "finding": "In MrOS and SOF, a PSG mean nocturnal respiratory rate >= 16 /min "
                   "independently predicted cardiovascular and all-cause mortality."},
    "azarbarzin2019": {
        "citation": "Azarbarzin A, et al. The hypoxic burden of sleep apnoea predicts "
                    "cardiovascular disease-related mortality: the Osteoporotic Fractures in Men "
                    "Study and the Sleep Heart Health Study. Eur Heart J. 2019;40:1149-57.",
        "pmid": "30376054", "doi": "10.1093/eurheartj/ehy624", "verified": True,
        "finding": "The depth and duration of event-related desaturation (hypoxic burden), "
                   "unlike the AHI, predicted CVD mortality in two cohorts."},
    "apple_bd": {
        "citation": "Apple Inc. Estimating breathing disturbances and sleep apnea risk from "
                    "Apple Watch (validation white paper, 2024).",
        "pmid": None, "doi": None, "verified": False,
        "finding": "Vendor validation of the Watch's accelerometer-based breathing-disturbance "
                   "metric; not a peer-reviewed PubMed record, so not independently verified "
                   "here."},
    "phillips2017": {
        "citation": "Phillips AJK, et al. Irregular sleep/wake patterns are associated with "
                    "poorer academic performance and delayed circadian and sleep/wake timing. "
                    "Sci Rep. 2017;7:3216.",
        "pmid": "28607474", "doi": "10.1038/s41598-017-03171-4", "verified": True,
        "finding": "Introduced the Sleep Regularity Index; irregular sleepers had delayed "
                   "circadian timing and lower academic performance (r = 0.37 with SRI)."},
    "windred2024sri": {
        "citation": "Windred DP, et al. Sleep regularity is a stronger predictor of mortality "
                    "risk than sleep duration: a prospective cohort study. Sleep. "
                    "2024;47:zsad253.",
        "pmid": "37738616", "doi": "10.1093/sleep/zsad253", "verified": True,
        "finding": "In 60 977 UK Biobank participants, the more regular SRI quintiles had "
                   "20-48 % lower all-cause mortality; regularity out-predicted duration."},
    "windred2024light": {
        "citation": "Windred DP, et al. Brighter nights and darker days predict higher "
                    "mortality risk: a prospective analysis of personal light exposure in "
                    ">88,000 individuals. Proc Natl Acad Sci U S A. 2024;121:e2405924121.",
        "pmid": "39405349", "doi": "10.1073/pnas.2405924121", "verified": True,
        "finding": "Brighter day light was associated with incrementally lower, and brighter "
                   "night light with higher, all-cause mortality (UK Biobank light sensors)."},
    "vansomeren1999": {
        "citation": "Van Someren EJ, et al. Bright light therapy: improved sensitivity to its "
                    "effects on rest-activity rhythms in Alzheimer patients by application of "
                    "nonparametric methods. Chronobiol Int. 1999;16:505-18.",
        "pmid": "10442243", "doi": "10.3109/07420529908998724", "verified": True,
        "finding": "The non-parametric indices (IS, IV, L5/M10, RA) detect changes in "
                   "rest-activity rhythm that cosinor-type fits miss."},
    "lyall2018": {
        "citation": "Lyall LM, et al. Association of disrupted circadian rhythmicity with mood "
                    "disorders, subjective wellbeing, and cognitive function: a cross-sectional "
                    "study of 91 105 participants from the UK Biobank. Lancet Psychiatry. "
                    "2018;5:507-14.",
        "pmid": "29776774", "doi": "10.1016/S2215-0366(18)30139-1", "verified": True,
        "finding": "Lower relative amplitude of the rest-activity rhythm was associated with "
                   "depression, bipolar disorder, mood instability, loneliness, lower wellbeing "
                   "and slower reaction times."},
    "cornelissen2014": {
        "citation": "Cornelissen G. Cosinor-based rhythmometry. Theor Biol Med Model. "
                    "2014;11:16.",
        "pmid": "24725531", "doi": "10.1186/1742-4682-11-16", "verified": True,
        "finding": "Methods review: least-squares cosinor estimates MESOR, amplitude and "
                   "acrophase from non-equidistant data, with confidence intervals."},
    "smarr2020": {
        "citation": "Smarr BL, et al. Feasibility of continuous fever monitoring using wearable "
                    "devices. Sci Rep. 2020;10:21640.",
        "pmid": "33318528", "doi": "10.1038/s41598-020-78355-6", "verified": True,
        "finding": "Illness-associated rises in wearable peripheral (finger) temperature were "
                   "visible against each person's own baseline and tracked self-reported fever."},
    "wittmann2006": {
        "citation": "Wittmann M, Dinich J, Merrow M, Roenneberg T. Social jetlag: misalignment "
                    "of biological and social time. Chronobiol Int. 2006;23:497-509.",
        "pmid": "16687322", "doi": "10.1080/07420520500545979", "verified": True,
        "finding": "Defined social jet lag (work-day vs free-day sleep timing); it was linked to "
                   "poorer wellbeing and more stimulant use."},
    "roenneberg2012": {
        "citation": "Roenneberg T, Allebrandt KV, Merrow M, Vetter C. Social jetlag and "
                    "obesity. Curr Biol. 2012;22:939-43.",
        "pmid": "22578422", "doi": "10.1016/j.cub.2012.03.038", "verified": True,
        "finding": "Beyond sleep duration, more social jet lag was associated with higher BMI."},
    "studenski2011": {
        "citation": "Studenski S, et al. Gait speed and survival in older adults. JAMA. "
                    "2011;305:50-8.",
        "pmid": "21205966", "doi": "10.1001/jama.2010.1923", "verified": True,
        "finding": "Pooled 9 cohorts: each 0.1 m/s faster gait speed, HR 0.88 for death."},
    "verghese2009": {
        "citation": "Verghese J, Holtzer R, Lipton RB, Wang C. Quantitative gait markers and "
                    "incident fall risk in older adults. J Gerontol A Biol Sci Med Sci. "
                    "2009;64:896-901.",
        "pmid": "19349593", "doi": "10.1093/gerona/glp033", "verified": True,
        "finding": "Slower gait, longer double-support phase and more stride variability "
                   "independently predicted falls in adults aged 70+."},
    "apple_mobility": {
        "citation": "Apple Inc. Measuring walking quality through iPhone mobility metrics / "
                    "Walking Steadiness (white papers, 2021-2022).",
        "pmid": None, "doi": None, "verified": False,
        "finding": "Vendor validation of the iPhone's walking speed, step length, asymmetry, "
                   "double support and steadiness classification; not a PubMed record, not "
                   "independently verified here."},
    "basner2014": {
        "citation": "Basner M, et al. Auditory and non-auditory effects of noise on health. "
                    "Lancet. 2014;383:1325-32.",
        "pmid": "24183105", "doi": "10.1016/S0140-6736(13)61613-X", "verified": True,
        "finding": "Review: environmental noise disturbs sleep and is linked to hypertension "
                   "and cardiovascular disease."},
}


def refs(*ids: str) -> List[dict]:
    out = []
    for i in ids:
        r = dict(REFS[i])
        r["id"] = i
        out.append(r)
    return out


__all__ = ["REFS", "refs"]
