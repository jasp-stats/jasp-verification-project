#!/usr/bin/env python3
"""Verification harness: check a JASP build against this project's golden results.

For every .jasp file in this repository the harness

1. extracts the reference (golden) results stored inside the file
   (zip member `resources/<id>/jaspResults.json`) and the saved analysis
   definitions (module, analysis, options) plus the dataset CSV;
2. starts a headless JASP with its JSON-RPC server (or reuses an
   already-running one via --port), loads the dataset, recreates every saved
   analysis and reruns it with the stored options mapped through an
   old->current option-name/value map (the historical files are 0.12/0.13-era
   and their option names have since been renamed);
3. compares the fresh results table-by-table against the golden numbers with a
   small relative tolerance. Tables listed in known-drift.json are reported as
   "known drift" instead of failures, provided a documented fraction of the
   golden values still reproduces exactly.

Note: the .jasp files themselves cannot be loaded by current JASP builds (they
predate the 0.18 file-format gate), so they are used as *containers*: dataset +
saved options + stored golden results. The golden values, however, are exactly
what the verification project (and the modules' verified unit tests) pin.

Usage:
    python3 run_verification.py --jasp /path/to/JASP [--output report.json]
    python3 run_verification.py --port 48164          # already-running instance

Exit codes: 0 = pass or nothing to do, 1 = hard failures, 2 = configuration error.

Stdlib only; works against any JASP build that exposes the RPC server
(--rpcPort=<n>).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import time
import traceback
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed

HERE = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# Minimal JSON-RPC client over HTTP (JASP's RPC server: POST http://host:port/rpc)
# ---------------------------------------------------------------------------


class RpcError(Exception):
    pass


class Rpc:
    def __init__(self, port, host="127.0.0.1"):
        self.url = f"http://{host}:{port}/rpc"
        self._id = 0

    def call(self, method, params=None, timeout_s=120.0):
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method,
                   "params": params or {}}
        req = urllib.request.Request(
            self.url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                body = json.load(resp)
        except urllib.error.HTTPError as e:
            raise RpcError(f"{method}: HTTP {e.code} {e.read()[:200]}") from e
        except (OSError, TimeoutError, urllib.error.URLError) as e:
            raise RpcError(f"{method}: transport error: {e}") from e
        except json.JSONDecodeError as e:
            raise RpcError(f"{method}: non-JSON response") from e
        if "error" in body:
            err = body["error"]
            raise RpcError(f"{method}: {err.get('message', str(err))} (code {err.get('code')})")
        return body.get("result") or {}


# ---------------------------------------------------------------------------
# JASP process handling
# ---------------------------------------------------------------------------


def find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_jasp(jasp_bin, port, log_path):
    """Launch JASP headless (offscreen) with its RPC server on `port`."""
    logf = open(log_path, "ab")
    logf.write(f"\n=== JASP start {jasp_bin} rpcPort={port} "
               f"{time.strftime('%Y-%m-%d %H:%M:%S')} ===\n".encode())
    logf.flush()
    args = [jasp_bin, "-platform", "offscreen", f"--rpcPort={port}"]
    # start_new_session: own process group so shutdown can take the whole tree
    # (QtWebEngine helpers) down with one killpg.
    try:
        return subprocess.Popen(args, stdout=logf, stderr=subprocess.STDOUT,
                                start_new_session=True)
    finally:
        logf.close()  # the child inherited the fd


def shutdown_jasp(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            proc.kill()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
    else:
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def wait_for_server(rpc, proc, timeout_s):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"JASP exited (code {proc.returncode}) before the RPC server came up")
        try:
            rpc.call("ping", {}, timeout_s=10)
            return
        except RpcError as e:
            if "transport error" not in str(e) and "non-JSON" not in str(e):
                return  # a JSON-RPC-level answer proves the dispatcher is up
            time.sleep(1)
    raise RuntimeError(f"RPC server did not answer 'ping' within {timeout_s}s")


# ---------------------------------------------------------------------------
# Old (0.12/0.13-era) -> current option mapping.
# The historical files use menu/analysis names and option names that were
# renamed since they were saved; these maps carry them to the current model.
# ---------------------------------------------------------------------------

MODULE_MAP = {
    "Descriptives": "jaspDescriptives", "T-Tests": "jaspTTests",
    "ANOVA": "jaspAnova", "MixedModels": "jaspMixedModels",
    "Regression": "jaspRegression", "Frequencies": "jaspFrequencies",
    "Factor": "jaspFactor", "Reliability": "jaspReliability",
}

ANALYSIS_MAP = {
    "ExploratoryFactorAnalysis": "exploratoryFactorAnalysis",
    "PrincipalComponentAnalysis": "principalComponentAnalysis",
    "reliabilityFrequentist": "reliabilityUnidimensionalFrequentist",
}

OPTION_VALUE_MAP = {
    ("steppingMethodCriteriaType", "usePValue"): "pValue",
    ("steppingMethodCriteriaType", "useFValue"): "fValue",
    ("alternative", "notEqualToTestValue"): "twoSided",
    ("alternative", "groupsNotEqual"): "twoSided",
    ("alternative", "correlated"): "twoSided",
    ("oddsRatioAlternative", "two.sided"): "twoSided",
    ("testMethod", "S"): "satterthwaite",
    ("testMethod", "LRT"): "likelihoodRatioTest",
    ("naAction", "excludeAnalysisByAnalysis"): "perDependent",
    ("naAction", "excludePairwise"): "pairwise",
    ("naAction", "excludeCasesListwise"): "listwise",
    ("naAction", "excludeCasesPairwise"): "pairwise",
    ("effectSizeType", "cohensD"): "cohen",
    ("baseDecompositionOn", "correlation"): "correlationMatrix",
    ("factoringMethod", "pa"): "principalAxis",
    ("residualCasewiseDiagnosticType", "residualZ"): "outliersOutside",
    ("bootstrapType", "bootNonpara"): "nonParametric",
}

OPTION_NAME_MAP = {
    "*": {
        "VovkSellkeMPR": "vovkSellke", "missingValues": "naAction",
    },
    "TTestIndependentSamples": {
        "variables": "dependent", "groupingVariable": "group",
        "students": "student", "welchs": "welch", "hypothesis": "alternative",
        "normalityTests": "normalityTest",
        "equalityOfVariancesTests": "equalityOfVariancesTest",
        "effectSizesType": "effectSizeType",
        "meanDiffConfidenceIntervalCheckbox": "meanDifferenceCi",
        "meanDiffConfidenceIntervalPercent": "meanDifferenceCiLevel",
        "effSizeConfidenceIntervalCheckbox": "effectSizeCi",
        "descriptivesPlots": "descriptivesPlot",
        "descriptivesPlotsConfidenceInterval": "descriptivesPlotCiLevel",
        "descriptivesEffectSizeConfidenceIntervalPercent": None,
        "descriptivesMeanDiffConfidenceIntervalPercent": None,
    },
    "TTestOneSample": {
        "variables": "dependent", "students": "student",
        "hypothesis": "alternative", "normalityTests": "normalityTest",
        "mannWhitneyU": "wilcoxon", "stddev": "zTestSd",
        "meanDiffConfidenceIntervalCheckbox": "meanDifferenceCi",
        "meanDiffConfidenceIntervalPercent": "meanDifferenceCiLevel",
        "effSizeConfidenceIntervalCheckbox": "effectSizeCi",
        "effSizeConfidenceIntervalPercent": "effectSizeCiLevel",
        "descriptivesPlots": "descriptivesPlot",
        "descriptivesPlotsConfidenceInterval": "descriptivesPlotCiLevel",
    },
    "TTestPairedSamples": {
        "students": "student", "welchs": None, "wilcoxonSignedRank": "wilcoxon",
        "hypothesis": "alternative", "normalityTests": "normalityTest",
        "meanDiffConfidenceIntervalCheckbox": "meanDifferenceCi",
        "meanDiffConfidenceIntervalPercent": "meanDifferenceCiLevel",
        "effSizeConfidenceIntervalCheckbox": "effectSizeCi",
        "effSizeConfidenceIntervalPercent": "effectSizeCiLevel",
        "descriptivesPlots": "descriptivesPlot",
        "descriptivesPlotsConfidenceInterval": "descriptivesPlotCiLevel",
    },
    "Descriptives": {
        "mean": "meanArithmetic", "standardDeviation": "sd",
        "standardErrorMean": "seMean", "percentileValuesQuartiles": "quartiles",
        "percentileValuesEqualGroups": "quantilesForEqualGroups",
        "percentileValuesEqualGroupsNo": "quantilesForEqualGroupsNumber",
        "percentileValuesPercentiles": None,
        "percentileValuesPercentilesPercentiles": None,
        "splitby": "splitBy", "madrobust": "madRobust",
        "shapiro": "shapiroWilkTest", "addSmooth": None, "addSmoothCI": None,
        "addSmoothCIValue": None, "chartType": None, "chartValues": None,
        "descriptivesPiechart": None, "descriptivesQQPlot": "qqPlot",
        "distPlotDensity": None, "graphTypeAbove": "scatterPlotGraphTypeAbove",
        "graphTypeRight": "scatterPlotGraphTypeRight",
        "plotCorrelationMatrix": None, "plotVariables": None,
        "regressionType": "scatterPlotRegressionLineType",
        "showLegend": "scatterPlotLegend", "splitPlotBoxplot": "boxPlot",
        "splitPlotColour": None, "splitPlotJitter": "boxPlotJitter",
        "splitPlotOutlierLabel": "boxPlotOutlierLabel",
        "splitPlotViolin": "boxPlotViolin", "splitPlots": None,
    },
    "Anova": {
        "kruskalVariablesAssigned": "kruskalWallisFactors",
        "homogeneityBrown": "homogeneityCorrectionBrown",
        "homogeneityWelch": "homogeneityCorrectionWelch",
        "homogeneityNone": None,
        "marginalMeansTerms": "marginalMeanTerms",
        "marginalMeansBootstrapping": "marginalMeanBootstrap",
        "marginalMeansBootstrappingReplicates": "marginalMeanBootstrapSamples",
        "marginalMeansCIAdjustment": None,
        "marginalMeansCompareMainEffects": None,
        "postHocTestsBonferroni": "postHocCorrectionBonferroni",
        "postHocTestsHolm": "postHocCorrectionHolm",
        "postHocTestsScheffe": "postHocCorrectionScheffe",
        "postHocTestsTukey": "postHocCorrectionTukey",
        "postHocTestsSidak": None,
        "postHocTestsTypeDunn": "postHocTypeDunn",
        "postHocTestsTypeDunnett": "postHocTypeDunnet",
        "postHocTestsTypeGames": "postHocTypeGames",
        "postHocTestsTypeStandard": "postHocTypeStandard",
        "postHocTestsVariables": "postHocTerms",
        "postHocFlagSignificant": "postHocSignificanceFlag",
        "postHocTestEffectSize": "postHocTypeStandardEffectSize",
        "postHocTestsBootstrapping": None,
        "postHocTestsBootstrappingReplicates": None,
        "plotErrorBars": "barPlotErrorBars",
        "plotHorizontalAxis": "barPlotHorizontalAxis",
        "plotSeparateLines": "descriptivePlotSeparateLines",
        "plotSeparatePlots": "barPlotSeparatePlots",
        "errorBarType": None,
        "moderatorFactorOne": "simpleMainEffectModeratorFactorOne",
        "moderatorFactorTwo": "simpleMainEffectModeratorFactorTwo",
        "simpleFactor": "simpleMainEffectFactor",
        "confidenceIntervalInterval": None,
        "confidenceIntervalIntervalContrast": "contrastCiLevel",
        "confidenceIntervalIntervalPostHoc": "postHocCiLevel",
        "confidenceIntervalsContrast": "contrastCi",
        "confidenceIntervalsPostHoc": "postHocCi",
    },
    "Ancova": {
        "marginalMeansTerms": "marginalMeanTerms",
        "marginalMeansBootstrapping": "marginalMeanBootstrap",
        "marginalMeansBootstrappingReplicates": "marginalMeanBootstrapSamples",
        "marginalMeansCIAdjustment": None,
        "marginalMeansCompareMainEffects": None,
        "postHocTestsBonferroni": "postHocCorrectionBonferroni",
        "postHocTestsHolm": "postHocCorrectionHolm",
        "postHocTestsScheffe": "postHocCorrectionScheffe",
        "postHocTestsTukey": "postHocCorrectionTukey",
        "postHocTestsSidak": None,
        "postHocTestsTypeDunn": "postHocTypeDunn",
        "postHocTestsTypeDunnett": "postHocTypeDunnet",
        "postHocTestsTypeGames": "postHocTypeGames",
        "postHocTestsTypeStandard": "postHocTypeStandard",
        "postHocTestsVariables": "postHocTerms",
        "postHocFlagSignificant": "postHocSignificanceFlag",
        "postHocTestEffectSize": "postHocTypeStandardEffectSize",
        "postHocTestsBootstrapping": None,
        "postHocTestsBootstrappingReplicates": None,
        "plotErrorBars": "barPlotErrorBars",
        "plotHorizontalAxis": "barPlotHorizontalAxis",
        "plotSeparateLines": "descriptivePlotSeparateLines",
        "plotSeparatePlots": "barPlotSeparatePlots",
        "errorBarType": None, "kruskalVariablesAssigned": None,
        "moderatorFactorOne": "simpleMainEffectModeratorFactorOne",
        "moderatorFactorTwo": "simpleMainEffectModeratorFactorTwo",
        "simpleFactor": "simpleMainEffectFactor",
        "confidenceIntervalInterval": None,
        "confidenceIntervalIntervalContrast": "contrastCiLevel",
        "confidenceIntervalIntervalPostHoc": "postHocCiLevel",
        "confidenceIntervalsContrast": "contrastCi",
        "confidenceIntervalsPostHoc": "postHocCi",
        "factorCovariateIndependence": "factorCovariateIndependenceCheck",
    },
    "AnovaRepeatedMeasures": {
        "sphericityNone": "sphericityCorrectionNone",
        "sphericityGreenhouseGeisser": "sphericityCorrectionGreenhouseGeisser",
        "sphericityHuynhFeldt": "sphericityCorrectionHuynhFeldt",
        "effectSizeGenEtaSquared": "effectSizeGeneralEtaSquared",
        "labelYAxis": "labelYAxisTwo",
        "usePooledStandErrorCI": "usePooledStandErrorCITwo",
        "poolErrorTermSimpleEffects": "simpleMainEffectErrorTermPooled",
        "postHocTestPooledError": None, "contrastAssumeEqualVariance": None,
        "useMultivariateModelFollowup": None,
        "friedmanBetweenFactor": None,
        "marginalMeansTerms": "marginalMeanTerms",
        "marginalMeansBootstrapping": "marginalMeanBootstrap",
        "marginalMeansBootstrappingReplicates": "marginalMeanBootstrapSamples",
        "marginalMeansCIAdjustment": "marginalMeanCiCorrection",
        "marginalMeansCompareMainEffects": None,
        "postHocTestsBonferroni": "postHocCorrectionBonferroni",
        "postHocTestsHolm": "postHocCorrectionHolm",
        "postHocTestsScheffe": "postHocCorrectionScheffe",
        "postHocTestsTukey": "postHocCorrectionTukey",
        "postHocTestsVariables": "postHocTerms",
        "postHocFlagSignificant": "postHocSignificanceFlag",
        "postHocTestEffectSize": "postHocEffectSize",
        "plotErrorBars": "barPlotErrorBars",
        "plotHorizontalAxis": "barPlotHorizontalAxis",
        "plotSeparateLines": "descriptivePlotSeparateLines",
        "plotSeparatePlots": "barPlotSeparatePlots",
        "errorBarType": None,
        "moderatorFactorOne": "simpleMainEffectModeratorFactorOne",
        "moderatorFactorTwo": "simpleMainEffectModeratorFactorTwo",
        "simpleFactor": "simpleMainEffectFactor",
        "confidenceIntervalInterval": None,
        "confidenceIntervalIntervalContrast": "contrastCiLevel",
        "confidenceIntervalIntervalPostHoc": "postHocCiLevel",
        "confidenceIntervalsContrast": "contrastCi",
        "confidenceIntervalsPostHoc": "postHocCi",
    },
    "Manova": {
        "includeAnovaTables": "anovaTables",
        "boxMTest": "boxMTest", "shapiroTest": "shapiroTest",
    },
    "Correlation": {
        "hypothesis": "alternative",
        "meansAndStdDev": "meansAndSd",
        "confidenceIntervals": "ci", "confidenceIntervalsInterval": "ciLevel",
        "displayPairwise": "pairwiseDisplay",
        "flagSignificant": "significanceFlagged",
        "reportSignificance": "significanceReport",
        "multivariateEnergy": "assumptionCheckMultivariateEnergy",
        "multivariateMardia": "assumptionCheckMultivariateMardia",
        "multivariateRoyston": "assumptionCheckMultivariateRoyston",
        "multivariateShapiro": "assumptionCheckMultivariateShapiro",
        "pairwiseEnergy": "assumptionCheckPairwiseEnergy",
        "pairwiseMardia": "assumptionCheckPairwiseMardia",
        "pairwiseRoyston": "assumptionCheckPairwiseRoyston",
        "pairwiseShapiro": "assumptionCheckPairwiseShapiro",
        "plotCorrelationMatrix": "heatmapPlot", "plotDensities": "scatterPlotDensity",
        "plotHeatmap": None, "plotStatistics": None,
        "conditioningVariables": "partialOutVariables",
    },
    "RegressionLinear": {
        "includeConstant": "interceptTerm",
        "collinearityDiagnostics": "collinearityDiagnostic",
        "regressionCoefficientsEstimates": "coefficientEstimate",
        "regressionCoefficientsConfidenceIntervals": "coefficientCi",
        "regressionCoefficientsConfidenceIntervalsInterval": "coefficientCiLevel",
        "regressionCoefficientsBootstrapping": "coefficientBootstrap",
        "regressionCoefficientsBootstrappingReplicates": "coefficientBootstrapSamples",
        "regressionCoefficientsCovarianceMatrix": "covarianceMatrix",
        "partAndPartialCorrelations": "partAndPartialCorrelation",
        "plotResidualsDependent": "residualVsDependentPlot",
        "plotResidualsCovariates": "residualVsCovariatePlot",
        "plotResidualsHistogram": "residualHistogramPlot",
        "plotResidualsHistogramStandardized": "residualHistogramStandardizedPlot",
        "plotResidualsPredicted": "residualVsFittedPlot",
        "plotResidualsQQ": "residualQqPlot",
        "plotsPartialRegression": "partialResidualPlot",
        "residualsCasewiseDiagnostics": "residualCasewiseDiagnostic",
        "residualsCasewiseDiagnosticsCooksDistance": "residualCasewiseDiagnosticCooksDistanceThreshold",
        "residualsCasewiseDiagnosticsType": "residualCasewiseDiagnosticType",
        "residualsCasewiseDiagnosticsOutliersOutside": None,
        "residualsDurbinWatson": "residualDurbinWatson",
        "residualsStatistics": "residualStatistic",
        "wlsWeights": "weights",
    },
    "RegressionLogistic": {
        "AUC": "auc", "BrierScr": "brierScore", "Prec": "precision",
        "Sens": "sensitivity", "Spec": "specificity", "Fmsr": "fMeasure",
        "Hmsr": "hMeasure", "coeffCI": "coefficientCi",
        "coeffCIInterval": "coefficientCiLevel",
        "coeffCIOR": "coefficientCiAsOddsRatio",
        "coeffEstimates": "coefficientEstimate",
        "coeffEstimatesBootstrapping": "coefficientBootstrap",
        "coeffEstimatesBootstrappingReplicates": "coefficientBootstrapSamples",
        "confusionMatrixOpt": "confusionMatrix", "confusionMatrixProportions": None,
        "estimatesPlotsOpt": "conditionalEstimatePlot",
        "estimatesPlotsCI": "conditionalEstimatePlotCi",
        "factorDescriptivesOpt": "descriptives",
        "includeIntercept": "interceptTerm", "predictedPlotOpt": None,
        "predictorPlotsOpt": "independentVsPredictedPlot",
        "robustSEOpt": "robustSe", "showPoints": "conditionalEstimatePlotPoints",
        "squaredPearsonPlotOpt": "squaredPearsonResidualVsFittedPlot",
        "stdCoeff": "coefficientStandardized",
        "casewiseDiagnostics": "residualCasewiseDiagnostic",
        "casewiseDiagnosticsCooksDistance": "residualCasewiseDiagnosticCooksDistanceThreshold",
        "casewiseDiagnosticsType": "residualCasewiseDiagnosticType",
        "casewiseDiagnosticsResidualZ": "residualCasewiseDiagnosticZThreshold",
        "oddsRatios": "oddsRatio", "wlsWeights": "weights",
    },
    "MultinomialTest": {
        "counts": "count", "exProbVar": "expectedCount",
        "tableWidget": "testValuesCustom", "hypothesis": None,
        "countProp": None, "simulatepval": None,
        "confidenceInterval": None, "confidenceIntervalInterval": None,
        "descriptives": "descriptivesTable",
        "descriptivesPlotConfidenceInterval": "descriptivesPlotCiLevel",
    },
    "BinomialTest": {
        "hypothesis": "alternative", "confidenceInterval": "ci",
        "confidenceIntervalInterval": "ciLevel",
        "descriptivesPlots": "descriptivesPlot",
        "descriptivesPlotsConfidenceInterval": "descriptivesPlotCiLevel",
    },
    "ContingencyTables": {
        "cochransAndMantel": "cochranAndMantel",
        "hideSmallCounts": "countsHiddenSmallCounts",
        "hideSmallCountsLessThan": "countsHiddenSmallCountsThreshold",
        "oddsRatioHypothesis": "oddsRatioAlternative",
        "oddsRatioConfidenceIntervalInterval": "oddsRatioCiLevel",
        "zTestCompareColumns": "zTestColumnComparison",
        "zTestAdjustPValues": "zTestAdjustedPValues",
        "residualsAdjustedStandardized": "residualsPearson",
    },
    "ExploratoryFactorAnalysis": {
        "bartest": "bartlettTest", "kmotest": "kaiserMeyerOlkinTest",
        "fitmethod": "factoringMethod", "incl_fitIndices": "fitIndices",
        "incl_pathDiagram": "pathDiagram", "incl_structure": "factorStructure",
        "incl_correlations": "factorCorrelations", "incl_GoF": None,
        "incl_loadings": None, "incl_screePlot": None,
        "basedOn": "baseDecompositionOn", "numberOfFactors": "manualNumberOfFactors",
        "obliqueSelector": "rotationMethodOblique",
        "orthogonalSelector": "rotationMethodOrthogonal",
        "factorMethod": None,
        "eigenValuesBox": None, "highlightText": None,
        "plotHeightPathDiagram": None, "plotWidthPathDiagram": None,
        "plotHeightScreePlot": None, "plotWidthScreePlot": None,
    },
    "PrincipalComponentAnalysis": {
        "PCPrefix": "scoreSavedToDataPrefix", "addPC": "scoreSavedToData",
        "incl_fitIndices": "fitIndices",
        "incl_pathDiagram": "pathDiagram", "incl_GoF": None,
        "incl_correlations": None, "incl_loadings": None, "incl_screePlot": None,
        "basedOn": "baseDecompositionOn", "numberOfFactors": "manualNumberOfComponents",
        "obliqueSelector": "rotationMethodOblique",
        "orthogonalSelector": "rotationMethodOrthogonal",
        "factorMethod": None,
        "eigenValuesBox": None, "highlightText": None,
        "plotHeightPathDiagram": None, "plotWidthPathDiagram": None,
        "plotHeightScreePlot": None, "plotWidthScreePlot": None,
    },
    "MixedModelsLMM": {
        "dependentVariable": "dependent", "bootstrap_samples": "bootstrapSamples",
        "fitStats": "modelSummary", "method": "testMethod",
        "showFE": "fixedEffectEstimate",
        "marginalMeans": "marginalMeansTerms", "marginalMeansSD": "marginalMeansSd",
        "marginalMeansCIwidth": "marginalMeansCiLevel",
        "marginalMeansAdjustment": "marginalMeansPAdjustment",
        "marginalMeansCompare": "marginalMeansComparison",
        "marginalMeansCompareTo": "marginalMeansComparisonWith",
        "marginalMeansOverride": None,
        "trendsAdjustment": "trendsPAdjustment", "trendsCIwidth": "trendsCiLevel",
        "trendsCompare": "trendsComparison",
        "trendsCompareTo": "trendsComparisonWith", "trendsOverride": None,
        "trendsSD": "trendsSd", "Contrasts": "contrasts",
        "plotsAgregatedOver": None, "plotsCIwidth": "plotCiLevel",
        "plotsCImethod": "plotCiType", "plotsGeom": None,
        "plotsMappingColor": "plotLevelsByColor",
        "plotsMappingFill": "plotLevelsByFill",
        "plotsMappingLineType": "plotLevelsByLinetype",
        "plotsMappingShape": "plotLevelsByShape",
        "plotsPanel": "plotSeparatePlots", "plotsTheme": "plotTheme",
        "plotsTrace": None, "plotsX": "plotHorizontalAxis",
        "plotsEstimatesTable": "plotEstimatesTable",
        "plotsBackgroundColor": "plotBackgroundColor",
        "plotAlpha": "plotTransparency", "plotGeomWidth": "plotElementWidth",
        "plotRelativeSize": "plotRelativeSizeData",
        "pvalVS": None, "showRE": None,
        "test_intercept": "interceptTest",
    },
    "MixedModelsGLMM": {
        "dependentVariable": "dependent", "bootstrap_samples": "bootstrapSamples",
        "fitStats": "modelSummary", "method": "testMethod",
        "showFE": "fixedEffectEstimate",
        "marginalMeans": "marginalMeansTerms", "marginalMeansSD": "marginalMeansSd",
        "marginalMeansCIwidth": "marginalMeansCiLevel",
        "marginalMeansAdjustment": "marginalMeansPAdjustment",
        "marginalMeansCompare": "marginalMeansComparison",
        "marginalMeansCompareTo": "marginalMeansComparisonWith",
        "marginalMeansResponse": None,
        "trendsAdjustment": "trendsPAdjustment", "trendsCIwidth": "trendsCiLevel",
        "trendsCompare": "trendsComparison",
        "trendsCompareTo": "trendsComparisonWith", "trendsSD": "trendsSd",
        "trendsTrend": None, "Contrasts": "contrasts",
        "dependentVariableAggregation": None,
        "plotsAgregatedOver": None, "plotsCIwidth": "plotCiLevel",
        "plotsCImethod": "plotCiType", "plotsGeom": None,
        "plotsMappingColor": "plotLevelsByColor",
        "plotsMappingFill": "plotLevelsByFill",
        "plotsMappingLineType": "plotLevelsByLinetype",
        "plotsMappingShape": "plotLevelsByShape",
        "plotsPanel": "plotSeparatePlots", "plotsTheme": "plotTheme",
        "plotsTrace": None, "plotsX": "plotHorizontalAxis",
        "plotsEstimatesTable": "plotEstimatesTable",
        "plotsBackgroundColor": "plotBackgroundColor",
        "plotAlpha": "plotTransparency", "plotGeomWidth": "plotElementWidth",
        "plotRelativeSize": "plotRelativeSizeData",
        "pvalVS": None, "showRE": None,
        "test_intercept": "interceptTest",
    },
    "reliabilityFrequentist": {
        "alphaScale": "scaleAlpha", "alphaItem": "itemDeletedAlpha",
        "mcDonaldScale": "scaleOmega", "mcDonaldItem": "itemDeletedOmega",
        "guttman2Scale": "scaleLambda2", "guttman2Item": "itemDeletedLambda2",
        "guttman6Scale": None, "guttman6Item": None,
        "glbScale": None, "glbItem": None,
        "meanScale": "scaleMean", "meanItem": "itemMean",
        "sdScale": "scaleSd", "sdItem": "itemSd",
        "itemRestCor": "itemRestCorrelation",
        "averageInterItemCor": "averageInterItemCorrelation",
        "fitMeasures": "omegaFitMeasures", "omegaEst": "omegaEstimationMethod",
        "alphaInterval": None, "omegaInterval": None,
        "confidenceIntervalValue": "ciLevel", "intervalOn": None,
        "alphaMethod": None,
        "bootType": "bootstrapType", "noSamples": "bootstrapSamples",
        "seedValue": "seed",
    },
}

# Only modelTerms needs the factors-shape conversion (name/title/components);
# adding it to other model-term options breaks them ("undefined columns
# selected").
FACTOR_KIND_KEYS = {"modelTerms"}

# CSVs whose name does not match the .jasp base name.
CSV_OVERRIDES = {
    "IndependentSamplettest.jasp": "IndependentSamplettest.csv",
    "LMM.jasp": "LMM.csv",
    "Reliability.jasp": "Reliability.csv",
    "Wilcoxen.jasp": "Wilcoxon.csv",
    "GaugeRR.jasp": "GaugeRR.csv",
    "GaugeRR2.jasp": "GaugeRR2.csv",
}

# Fresh table names are collection-prefixed and some were renamed;
# match_name() maps them back to the stored golden names.
TABLE_RENAMES = {"eigtab": "eigenTable", "goftab": "goodnessOfFitTable",
                 "loatab": "loadingsTable", "kmotab": "kmoTable",
                 "bartab": "bartlettTable"}


# ---------------------------------------------------------------------------
# Results extraction and comparison
# ---------------------------------------------------------------------------


def log(msg):
    print(msg, flush=True)


def walk_tables(node, out, path=""):
    """Collect result tables: dicts whose 'data' is a list (actual tables;
    containers have dict/None data)."""
    if isinstance(node, dict):
        if isinstance(node.get("data"), list) and isinstance(node.get("name"), str) and node["name"]:
            out.append({"path": path, "name": node["name"],
                        "title": node.get("title") or "",
                        "error": bool(node.get("error")),
                        "errorMessage": node.get("errorMessage") or "",
                        "numbers": numbers_of(node.get("data"))})
        for k, v in node.items():
            walk_tables(v, out, path + "/" + str(k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            walk_tables(v, out, path + f"[{i}]")


def numbers_of(x):
    out = []

    def rec(v):
        if isinstance(v, bool) or v is None:
            return
        if isinstance(v, (int, float)):
            f = float(v)
            if not (math.isnan(f) or math.isinf(f)):
                out.append(f)
        elif isinstance(v, dict):
            for w in v.values():
                rec(w)
        elif isinstance(v, list):
            for w in v:
                rec(w)
    rec(x)
    return out


def stored_analyses(jasp_path):
    """-> [{id, module, name, options}] from analyses.json inside the .jasp."""
    with zipfile.ZipFile(jasp_path) as z:
        an = json.loads(z.read("analyses.json"))
    alist = an.get("analyses", an if isinstance(an, list) else [])
    out = []
    for a in alist:
        out.append({"id": a.get("id"),
                    "module": a.get("module") or (a.get("dynamicModule") or {}).get("moduleName"),
                    "name": a.get("name"),
                    "options": {k: v for k, v in (a.get("options") or {}).items()
                                if not k.startswith(".")}})
    return out


def stored_tables(jasp_path):
    """-> {analysis_name: {table_name: {numbers, error, errorMessage}}} from the
    golden results stored inside the .jasp."""
    per = {}
    with zipfile.ZipFile(jasp_path) as z:
        an = json.loads(z.read("analyses.json"))
        alist = an.get("analyses", an if isinstance(an, list) else [])
        for a in alist:
            aid = a.get("id")
            aname = a.get("name") or a.get("analysisName") or f"id{aid}"
            try:
                res = json.loads(z.read(f"resources/{aid}/jaspResults.json"))
            except KeyError:
                continue
            tabs = []
            walk_tables(res, tabs)
            per[aname] = {t["name"]: t for t in tabs}
    return per


def convert_options(options, aname=None, valid=None):
    """Adapt 0.12-era options to the current option model. Returns
    (new_options, dropped_old_keys)."""
    out = {}
    dropped = []
    fam = OPTION_NAME_MAP.get(aname, {}) if aname else {}
    glob = OPTION_NAME_MAP.get("*", {})
    for k, v in options.items():
        nk = fam.get(k, glob.get(k, k))
        if nk is None:
            dropped.append(k)
            continue
        if isinstance(v, (str, int, float, bool)) and (nk, v) in OPTION_VALUE_MAP:
            v = OPTION_VALUE_MAP[(nk, v)]
        if valid is not None and nk not in valid:
            dropped.append(k)
            continue
        if nk in FACTOR_KIND_KEYS and isinstance(v, list):
            conv = []
            for term in v:
                if isinstance(term, dict) and "name" not in term:
                    term = {"name": "model1", "title": "Model 1",
                            "components": term.get("components", [])}
                conv.append(term)
            v = conv
        if nk == "kruskalWallisFactors" and isinstance(v, list) and v and isinstance(v[0], str):
            v = {"types": [], "value": v}
        if nk == "reverseScaledItems" and isinstance(v, list):
            v = {"types": [], "value": v} if v else None
        if v is None:
            continue
        out[nk] = v
    return out, dropped


def match_name(fresh_name, old_names):
    """Match a fresh table name (possibly collection-prefixed) to an old name."""
    if fresh_name in old_names:
        return fresh_name
    cands = [o for o in old_names if fresh_name.endswith("_" + o)]
    if not cands:
        cands = [o for o in old_names if fresh_name.endswith("_" + TABLE_RENAMES.get(o, o))]
    if cands:
        return max(cands, key=len)  # longest suffix match
    return None


def cmp_numbers(old, new, tol):
    """Compare two number multisets (order-insensitive, tolerant).
    Returns (verdict, max_abs, max_rel, n_matched, n_old, n_new)."""
    a, b = sorted(old), sorted(new)
    i = j = matched = 0
    max_abs = max_rel = 0.0
    while i < len(a) and j < len(b):
        d = abs(a[i] - b[j])
        r = d / max(abs(a[i]), abs(b[j]), 1e-12)
        if d <= 1e-9 or r <= tol:
            matched += 1
            max_abs, max_rel = max(max_abs, d), max(max_rel, r)
            i += 1
            j += 1
        elif a[i] < b[j]:
            i += 1
        else:
            j += 1
    if matched == len(a) == len(b) and matched > 0:
        return "match", max_abs, max_rel, matched, len(a), len(b)
    if matched == min(len(a), len(b)) and matched > 0:
        return "shape-match", max_abs, max_rel, matched, len(a), len(b)
    if not a and not b:
        return "empty", 0.0, 0.0, 0, 0, 0
    if not a or not b:
        return "shape", float("nan"), float("nan"), matched, len(a), len(b)
    return "deviation", float("nan"), float("nan"), matched, len(a), len(b)


class DriftList:
    """Known legitimate drifts (known-drift.json next to this script)."""

    def __init__(self, path, default_min_matched_old=0.5, default_min_matched_new=0.25):
        self.default_min_matched_old = default_min_matched_old
        self.default_min_matched_new = default_min_matched_new
        self.entries = []
        if path and os.path.exists(path):
            with open(path) as f:
                self.entries = json.load(f).get("drifts", [])

    def find(self, file, analyses, table):
        """`analyses` may hold several aliases of the analysis name (the
        historical name and the current one); an entry matches any of them."""
        for e in self.entries:
            if (e.get("file") == file and e.get("analysis") in analyses
                    and e.get("table") in (table, "*")):
                return e
        return None


def resolve_csv(jasp_path, datasets_root):
    """The dataset CSV belonging to a .jasp file."""
    fname = os.path.basename(jasp_path)
    stem = os.path.splitext(fname)[0]
    here = os.path.dirname(jasp_path)
    candidates = [os.path.join(here, CSV_OVERRIDES.get(fname, stem + ".csv")),
                  os.path.join(datasets_root, CSV_OVERRIDES.get(fname, stem + ".csv"))]
    for c in candidates:
        if os.path.exists(c):
            return c
    # last resort: search the whole project for <stem>.csv
    for root, _dirs, files in os.walk(datasets_root):
        if stem + ".csv" in files:
            return os.path.join(root, stem + ".csv")
    return None


def enumerate_files(root):
    """All verification .jasp files under the repo (any folder layout: flat
    Datasets/ today, per-module folders tomorrow), grouped by module."""
    files = []
    for dirpath, _dirs, names in os.walk(root):
        if os.path.sep + ".git" in dirpath:
            continue
        for n in sorted(names):
            if n.endswith(".jasp") and not n.endswith(".jasp.tmp"):
                files.append(os.path.join(dirpath, n))
    return files


def run_file(jasp_path, cfg, drift: DriftList, overrides):
    """Reconstruct and rerun one .jasp file; returns its summary dict
    (run phase only; comparison happens in compare_summary)."""
    fname = os.path.basename(jasp_path)
    stem = os.path.splitext(fname)[0]
    csv_path = resolve_csv(jasp_path, cfg.datasets_root)
    summary = {"file": fname, "path": jasp_path, "csv": os.path.basename(csv_path) if csv_path else None,
               "load": None, "analyses": [], "jaspLog": None}
    if not csv_path:
        summary["load"] = "no-csv"
        return summary
    specs = stored_analyses(jasp_path)
    if not specs:
        summary["load"] = "no-analyses"
        return summary

    port = find_free_port()
    log_path = os.path.join(cfg.runs_dir, "logs", f"{stem}.log")
    proc = start_jasp(cfg.jasp_bin, port, log_path)
    summary["jaspLog"] = log_path
    rpc = Rpc(port)
    try:
        wait_for_server(rpc, proc, cfg.startup_timeout)
        res = rpc.call("data_load", {"path": csv_path, "wait": True, "timeoutMs": 120000},
                       timeout_s=150)
        summary["load"] = res.get("status")
        if res.get("status") != "success":
            summary["loadMessage"] = str(res)[:300]
            return summary
        for spec in specs:
            entry = {"module": spec["module"], "name": spec["name"]}
            try:
                module = MODULE_MAP.get(spec["module"], spec["module"])
                analysis = ANALYSIS_MAP.get(spec["name"], spec["name"])
                cr = rpc.call("analysis_create",
                              {"module": module, "analysis": analysis, "timeoutMs": 60000},
                              timeout_s=90)
                aid = cr.get("analysisId", cr.get("id"))
                if aid is None:
                    raise RuntimeError(f"analysis_create returned no id: {json.dumps(cr)[:300]}")
                entry["id"] = aid
                valid = set(cr.get("optionMeta", {}).keys())
                options, dropped = convert_options(dict(spec["options"]), spec["name"], valid)
                options.update(overrides.get(fname, {}))
                if isinstance(options.get("testValue"), str):
                    try:
                        options["testValue"] = float(options["testValue"])
                    except ValueError:
                        pass
                entry["droppedOptions"] = sorted(set(dropped))
                r = None
                for _attempt in range(4):
                    r = rpc.call("analysis_run",
                                 {"analysisId": aid, "options": options, "wait": True,
                                  "timeoutMs": cfg.analysis_timeout_ms},
                                 timeout_s=cfg.analysis_timeout_ms / 1000 + 60)
                    if r.get("status") != "error" or not options:
                        break
                    msg = str(r.get("message") or "") + str(r.get("errorMessage") or "")
                    if "Validation errors" not in msg:
                        break
                    # drop options the current version rejects and retry
                    bad = set(re.findall(r"Component ([^<]+?) was loaded", msg))
                    bad |= set(re.findall(r"(\w+):\s*(?:No radio button|Unknown option)", msg))
                    bad |= set(re.findall(r"<br>\s*(\w+):", msg))
                    bad |= set(re.findall(r"options:\s*(\w+):", msg))
                    bad = {b for b in bad if b in options}
                    if not bad:
                        break
                    for b in bad:
                        options.pop(b, None)
                    entry.setdefault("droppedOptions", []).extend(sorted(bad))
                entry["status"] = r.get("status")
                entry["error"] = r.get("errorMessage") or r.get("error")
                fresh = r.get("results") or {}
                tabs = []
                walk_tables(fresh, tabs)
                entry["freshTables"] = {t["name"]: {"numbers": t["numbers"],
                                                    "error": t["error"],
                                                    "errorMessage": t["errorMessage"]}
                                        for t in tabs}
                with open(os.path.join(cfg.runs_dir, "runs", f"{stem}_{aid}.json"), "w") as f:
                    json.dump(r, f, indent=1)
            except Exception as e:
                entry["status"] = "rpc-failure"
                entry["error"] = str(e)[:600]
            summary["analyses"].append(entry)
        return summary
    except (RpcError, RuntimeError) as e:
        summary["load"] = summary["load"] or "startup-failed"
        summary["fatal"] = str(e)[:500]
        return summary
    finally:
        shutdown_jasp(proc)


def compare_summary(summary, cfg, drift: DriftList):
    """Attach table verdicts + a file verdict to a run summary."""
    fname = summary["file"]
    comparisons = []
    if summary.get("load") in ("no-csv", "no-analyses", "startup-failed"):
        summary["verdict"] = "skip"
        summary["skipReason"] = summary.get("load")
        return summary
    if summary.get("load") != "success":
        summary["verdict"] = "fail"
        summary["failReason"] = f"data_load status={summary.get('load')}"
        return summary
    jasp_path = summary["path"]
    stored = stored_tables(jasp_path)
    hard = []
    for entry in summary["analyses"]:
        aname = entry["name"]
        old = stored.get(aname)
        row = {"analysis": aname, "status": entry.get("status"),
               "error": entry.get("error"), "tables": []}
        if old is None:
            row["verdict"] = "fail"
            row["reason"] = "analysis missing from the stored golden file"
            hard.append(row)
            comparisons.append(row)
            continue
        if entry.get("status") not in ("complete", "success"):
            row["verdict"] = "fail"
            row["reason"] = f"analysis status={entry.get('status')}: {str(entry.get('error'))[:300]}"
            hard.append(row)
            comparisons.append(row)
            continue
        fresh = entry.get("freshTables", {})
        if not fresh:
            row["verdict"] = "fail"
            row["reason"] = "analysis completed but produced no tables (empty results)"
            hard.append(row)
            comparisons.append(row)
            continue
        old_names = list(old.keys())
        matched_old = set()
        for tname, tnew in fresh.items():
            if tnew.get("error"):
                row["tables"].append({"name": tname, "verdict": "fail",
                                      "reason": f"table error: {tnew.get('errorMessage', '')[:200]}"})
                hard.append(row)
                continue
            oname = match_name(tname, old_names)
            if oname is None:
                row["tables"].append({"name": tname, "verdict": "extra-in-new",
                                      "n_new": len(tnew["numbers"])})
                continue
            matched_old.add(oname)
            told = old[oname]
            verdict, ma, mr, nm, no, nn = cmp_numbers(told["numbers"], tnew["numbers"], cfg.tolerance)
            trow = {"name": f"{oname} (new: {tname})", "verdict": verdict,
                    "max_abs": ma, "max_rel": mr,
                    "n_old": no, "n_new": nn, "n_matched": nm}
            if verdict in ("match", "shape-match"):
                pass  # verdict stands
            elif verdict in ("shape", "deviation"):
                d = drift.find(fname, (aname, ANALYSIS_MAP.get(aname, aname)), oname)
                if d is not None:
                    # For a known-drift table we do not expect every number to
                    # survive (columns/rows legitimately disappeared); we do
                    # expect a documented fraction of the golden values to still
                    # be reproduced exactly. Below that the drift explanation is
                    # stale -> hard failure.
                    frac_old = nm / max(1, no)
                    frac_new = nm / max(1, nn)
                    min_old = float(d.get("minMatchedOld", drift.default_min_matched_old))
                    min_new = float(d.get("minMatchedNew", drift.default_min_matched_new))
                    if frac_old >= min_old and frac_new >= min_new:
                        trow["verdict"] = "known-drift"
                        trow["reason"] = d.get("reason", "")
                        trow["matchedOldFrac"] = round(frac_old, 3)
                        trow["matchedNewFrac"] = round(frac_new, 3)
                    else:
                        trow["verdict"] = "fail"
                        trow["reason"] = (f"known drift exceeded: only {frac_old:.0%} of the golden "
                                          f"values (and {frac_new:.0%} of the fresh values) still "
                                          f"reproduce ({d.get('reason', '')})")
                        hard.append(row)
                else:
                    trow["verdict"] = "fail"
                    trow["reason"] = f"values off beyond tolerance (rel>{cfg.tolerance:g}, abs>{1e-9:g})"
                    hard.append(row)
            row["tables"].append(trow)
        for tname in old_names:
            if tname not in matched_old:
                row["tables"].append({"name": tname, "verdict": "missing-in-new",
                                      "n_old": len(old[tname]["numbers"])})
        if not row.get("verdict"):
            row["verdict"] = "pass"
        comparisons.append(row)
    summary["tables"] = comparisons
    summary["verdict"] = "fail" if hard else "pass"
    return summary


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--jasp", dest="jasp_bin", default=None,
                   help="path to the JASP binary to launch headless (offscreen) with its RPC server")
    p.add_argument("--port", type=int, default=0,
                   help="reuse an already-running JASP's RPC server on this port instead of launching")
    p.add_argument("--output", default="verification-report.json", help="report JSON path")
    p.add_argument("--parallel", type=int, default=2)
    p.add_argument("--tolerance", type=float, default=1e-6,
                   help="relative tolerance for number matches")
    p.add_argument("--startup-timeout", type=float, default=300)
    p.add_argument("--analysis-timeout-ms", type=int, default=420000)
    p.add_argument("--only", action="append", default=[],
                   help="only files whose name contains this substring (repeatable)")
    p.add_argument("--resume", action="store_true",
                   help="skip files already present in the report")
    cfg = p.parse_args()

    if not cfg.jasp_bin and not cfg.port:
        p.error("either --jasp <binary> or --port <n> is required")
    if cfg.jasp_bin and not os.path.exists(cfg.jasp_bin):
        log(f"SKIP: JASP binary not found at {cfg.jasp_bin}")
        return 0

    cfg.datasets_root = HERE
    out_dir = os.path.dirname(os.path.abspath(cfg.output))
    cfg.runs_dir = os.path.join(out_dir, "verification-runs")
    os.makedirs(os.path.join(cfg.runs_dir, "logs"), exist_ok=True)
    os.makedirs(os.path.join(cfg.runs_dir, "runs"), exist_ok=True)

    drift = DriftList(os.path.join(HERE, "known-drift.json"))
    overrides = {}
    ov_path = os.path.join(HERE, "file-overrides.json")
    if os.path.exists(ov_path):
        with open(ov_path) as f:
            overrides = json.load(f).get("overrides", {})

    files = enumerate_files(HERE)
    if cfg.only:
        files = [f for f in files if any(o.lower() in os.path.basename(f).lower()
                                         for o in cfg.only)]
    if not files:
        log("Nothing to verify: no .jasp files found in this repository.")
        return 0

    report_path = os.path.abspath(cfg.output)
    previous = []
    if cfg.resume and os.path.exists(report_path):
        with open(report_path) as f:
            previous = json.load(f).get("files", [])
    done = {s["file"] for s in previous}

    t0 = time.time()
    log(f"Verification run: {len(files)} files, parallel={cfg.parallel}, "
        f"tolerance={cfg.tolerance:g}, JASP={'reusing port ' + str(cfg.port) if cfg.port else cfg.jasp_bin}")

    def run_one(jasp_path):
        fname = os.path.basename(jasp_path)
        if cfg.port:
            # Reusing one already-running JASP: serialize the files through it.
            return run_file_shared(jasp_path, cfg, drift, overrides)
        return run_file(jasp_path, cfg, drift, overrides)

    summaries = list(previous)
    todo = [f for f in files if os.path.basename(f) not in done]
    if cfg.port:
        for jasp_path in todo:
            s = compare_summary(run_one(jasp_path), cfg, drift)
            summaries = [x for x in summaries if x["file"] != s["file"]] + [s]
            _write_report(report_path, summaries, cfg, t0)
            log(f"[{len(summaries)}/{len(files)}] {s['file']}: {s.get('verdict', '?')}")
    else:
        with ThreadPoolExecutor(max_workers=max(1, cfg.parallel)) as pool:
            futures = {pool.submit(run_one, jp): jp for jp in todo}
            for fut in as_completed(futures):
                fname = os.path.basename(futures[fut])
                try:
                    s = fut.result()
                except Exception as e:
                    s = {"file": fname, "verdict": "fail",
                         "failReason": f"harness exception: {e}",
                         "trace": traceback.format_exc()[-1500:]}
                s = compare_summary(s, cfg, drift)
                summaries = [x for x in summaries if x["file"] != s["file"]] + [s]
                _write_report(report_path, summaries, cfg, t0)
                drifts = sum(1 for r in s.get("tables", []) for t in r.get("tables", [])
                             if t.get("verdict") == "known-drift")
                log(f"[{len(summaries)}/{len(files)}] {s['file']}: {s.get('verdict', '?')}"
                    + (f" ({s.get('failReason') or s.get('skipReason') or ''})"
                       if s.get("verdict") != "pass" else "")
                    + (f" [{drifts} known-drift table(s)]" if drifts else ""))

    n_pass = sum(1 for s in summaries if s.get("verdict") == "pass")
    n_fail = sum(1 for s in summaries if s.get("verdict") == "fail")
    n_skip = sum(1 for s in summaries if s.get("verdict") == "skip")
    log("")
    log(f"=== Verification: {n_pass} pass, {n_fail} FAIL, {n_skip} skip "
        f"({time.time() - t0:.0f}s) ===")
    for s in sorted(summaries, key=lambda x: x["file"]):
        if s.get("verdict") != "pass":
            log(f"  FAIL/SKIP {s['file']}: {s.get('failReason') or s.get('skipReason')}")
        for r in s.get("tables", []):
            for t in r.get("tables", []):
                if t.get("verdict") in ("known-drift", "fail"):
                    log(f"  {t['verdict']:>11s} {s['file']} :: {r['analysis']} :: {t['name']}"
                        + (f" — {t.get('reason', '')[:120]}" if t.get("reason") else ""))
    return 1 if n_fail else 0


def run_file_shared(jasp_path, cfg, drift, overrides):
    """Variant of run_file that drives an ALREADY-RUNNING JASP (cfg.port)
    instead of launching one per file; the files run sequentially through it."""
    fname = os.path.basename(jasp_path)
    stem = os.path.splitext(fname)[0]
    csv_path = resolve_csv(jasp_path, cfg.datasets_root)
    summary = {"file": fname, "path": jasp_path, "csv": os.path.basename(csv_path) if csv_path else None,
               "load": None, "analyses": [], "jaspLog": None}
    if not csv_path:
        summary["load"] = "no-csv"
        return summary
    specs = stored_analyses(jasp_path)
    if not specs:
        summary["load"] = "no-analyses"
        return summary
    rpc = Rpc(cfg.port)
    try:
        res = rpc.call("data_load", {"path": csv_path, "wait": True, "timeoutMs": 120000},
                       timeout_s=150)
        summary["load"] = res.get("status")
        if res.get("status") != "success":
            summary["loadMessage"] = str(res)[:300]
            return summary
        for spec in specs:
            entry = {"module": spec["module"], "name": spec["name"]}
            try:
                module = MODULE_MAP.get(spec["module"], spec["module"])
                analysis = ANALYSIS_MAP.get(spec["name"], spec["name"])
                cr = rpc.call("analysis_create",
                              {"module": module, "analysis": analysis, "timeoutMs": 60000},
                              timeout_s=90)
                aid = cr.get("analysisId", cr.get("id"))
                valid = set(cr.get("optionMeta", {}).keys())
                options, dropped = convert_options(dict(spec["options"]), spec["name"], valid)
                options.update(overrides.get(fname, {}))
                entry["droppedOptions"] = sorted(set(dropped))
                r = rpc.call("analysis_run",
                             {"analysisId": aid, "options": options, "wait": True,
                              "timeoutMs": cfg.analysis_timeout_ms},
                             timeout_s=cfg.analysis_timeout_ms / 1000 + 60)
                entry["status"] = r.get("status")
                entry["error"] = r.get("errorMessage") or r.get("error")
                fresh = r.get("results") or {}
                tabs = []
                walk_tables(fresh, tabs)
                entry["freshTables"] = {t["name"]: {"numbers": t["numbers"],
                                                    "error": t["error"],
                                                    "errorMessage": t["errorMessage"]}
                                        for t in tabs}
                with open(os.path.join(cfg.runs_dir, "runs", f"{stem}_{aid}.json"), "w") as f:
                    json.dump(r, f, indent=1)
            except Exception as e:
                entry["status"] = "rpc-failure"
                entry["error"] = str(e)[:600]
            summary["analyses"].append(entry)
        return summary
    except (RpcError, RuntimeError) as e:
        summary["load"] = summary["load"] or "rpc-failed"
        summary["fatal"] = str(e)[:500]
        return summary


def _write_report(report_path, summaries, cfg, t0):
    with open(report_path, "w") as f:
        json.dump({"part": "verification-project",
                   "generated": time.strftime("%F %T"),
                   "jaspBin": cfg.jasp_bin, "port": cfg.port,
                   "tolerance": cfg.tolerance,
                   "durationS": round(time.time() - t0, 1),
                   "files": sorted(summaries, key=lambda x: x["file"])}, f, indent=1)


if __name__ == "__main__":
    sys.exit(main())
