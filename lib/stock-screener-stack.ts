import * as cdk from 'aws-cdk-lib/core';
import { Construct } from 'constructs';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as snsSubscriptions from 'aws-cdk-lib/aws-sns-subscriptions';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as sfn from 'aws-cdk-lib/aws-stepfunctions';
import * as tasks from 'aws-cdk-lib/aws-stepfunctions-tasks';
import * as events from 'aws-cdk-lib/aws-events';
import * as targets from 'aws-cdk-lib/aws-events-targets';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as cloudwatchActions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as apigateway from 'aws-cdk-lib/aws-apigateway';
import * as path from 'path';
import { PythonFunction } from '@aws-cdk/aws-lambda-python-alpha';

/**
 * StockScreenerStack
 *
 * 8-step pipeline (no artificial limits on stock selection):
 * 1. EDGAR Fetch — bulk fundamentals for ~5,000 stocks (~10 API calls)
 * 2. Pre-Screen — filter by EDGAR-available metrics (D/E, QR, OpMargin) → ~233
 * 3. Price Enrichment — Twelve Data prices for ALL ~233 passers (800/day limit OK)
 * 4. Full Screen — re-filter with price-based metrics (P/E, Price/FCF)
 * 5. News Fetch — articles for final passers
 * 6. Sentiment — Bedrock/Claude per article
 * 7. Score Calculator — investability score + DynamoDB persistence
 * 8. Alert Checker — threshold monitoring + SNS notifications
 *
 * Triggered daily Mon-Fri at 5PM America/New_York (EventBridge Scheduler, DST-aware),
 * after the 4PM close so Step 7 stores only final daily bars.
 */
export class StockScreenerStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // ==========================================
    // S3 BUCKET — Raw Data Lake
    // ==========================================
    const rawDataBucket = new s3.Bucket(this, 'RawDataBucket', {
      bucketName: `stock-screener-raw-data-${this.account}`,
      versioned: true,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
      lifecycleRules: [{
        transitions: [{
          storageClass: s3.StorageClass.INFREQUENT_ACCESS,
          transitionAfter: cdk.Duration.days(90),
        }],
      }],
    });

    // ==========================================
    // DYNAMODB — Single-Table Design
    // ==========================================
    const dataTable = new dynamodb.Table(this, 'DataTable', {
      tableName: 'stock-screener-data',
      partitionKey: { name: 'PK', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'SK', type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      timeToLiveAttribute: 'ttl',
    });

    dataTable.addGlobalSecondaryIndex({
      indexName: 'tracking-status-index',
      partitionKey: { name: 'tracking_status', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'last_updated', type: dynamodb.AttributeType.STRING },
      projectionType: dynamodb.ProjectionType.ALL,
    });

    // ==========================================
    // SNS TOPIC — Alerts
    // ==========================================
    const alertTopic = new sns.Topic(this, 'AlertTopic', {
      topicName: 'stock-screener-alerts',
      displayName: 'Stock Screener Alerts',
    });

    alertTopic.addSubscription(
      new snsSubscriptions.EmailSubscription('bahrigokhanyilmaz@gmail.com')
    );

    // ==========================================
    // LAMBDAS
    // ==========================================

    // Step 0: Market Gate — is the US market open today? (skips holidays/weekends)
    const marketGate = new PythonFunction(this, 'MarketGate', {
      functionName: 'stock-screener-market-gate',
      entry: path.join(__dirname, '../lambdas/market-gate'),
      index: 'handler.py',
      handler: 'handler',
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      timeout: cdk.Duration.seconds(30),
      memorySize: 128,
      description: 'Step 0: Skip the pipeline on weekends/market holidays (data-driven via Polygon)',
    });

    // Step 1: EDGAR fundamentals from each company's own filings (pure data fetch, no filtering)
    const fundamentalsFetcher = new PythonFunction(this, 'FundamentalsFetcher', {
      functionName: 'stock-screener-fundamentals-fetcher',
      entry: path.join(__dirname, '../lambdas/fundamentals-fetcher'),
      index: 'handler.py',
      handler: 'handler',
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      timeout: cdk.Duration.minutes(15),   // 538 s measured 2026-12-01: ~4,600 companyfacts requests at 9 req/s
      memorySize: 1769,   // one full vCPU: 4,600 companyfacts JSON parses + builds are CPU work (512 MB is ~0.3 vCPU)
      environment: {
        PROVIDER: 'edgar',
        RAW_DATA_BUCKET: rawDataBucket.bucketName,
        POLYGON_API_KEY_PARAM: '/stock-screener/polygon-api-key',   // stock splits after the latest filing
      },
      description: 'Step 1: EDGAR companyfacts fundamentals for every listed US company',
    });

    // Step 2 & 4: Stock Screener (same Lambda, called twice — pre-screen and full screen)
    const stockScreener = new lambda.Function(this, 'StockScreener', {
      functionName: 'stock-screener-filter',
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: 'handler.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '../lambdas/stock-screener')),
      timeout: cdk.Duration.seconds(60),
      memorySize: 256,
      environment: {
        RAW_DATA_BUCKET: rawDataBucket.bucketName,
        DATA_TABLE_NAME: dataTable.tableName,
      },
      description: 'Steps 2 & 4: Value filter (pre-screen computes industry medians)',
    });

    // Step 3: Price Enrichment (Polygon bulk prices + FMP analyst data)
    const priceEnrichment = new PythonFunction(this, 'PriceEnrichment', {
      functionName: 'stock-screener-price-enrichment',
      entry: path.join(__dirname, '../lambdas/enrichment'),
      index: 'handler.py',
      handler: 'handler',
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      timeout: cdk.Duration.minutes(15),
      memorySize: 256,
      environment: {
        POLYGON_API_KEY_PARAM: '/stock-screener/polygon-api-key',
        FMP_API_KEY_PARAM: '/stock-screener/fmp-api-key',
        RAW_DATA_BUCKET: rawDataBucket.bucketName,
        DATA_TABLE_NAME: dataTable.tableName,
      },
      description: 'Step 3: Polygon bulk prices + FMP ratios/growth/targets/grades + industry P/E',
    });

    // Step 5: News Fetcher (FMP)
    const newsFetcher = new PythonFunction(this, 'NewsFetcher', {
      functionName: 'stock-screener-news-fetcher',
      entry: path.join(__dirname, '../lambdas/news-fetcher'),
      index: 'handler.py',
      handler: 'handler',
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      timeout: cdk.Duration.minutes(15),
      memorySize: 256,
      environment: {
        RAW_DATA_BUCKET: rawDataBucket.bucketName,
        FMP_API_KEY_PARAM: '/stock-screener/fmp-api-key',
        DATA_TABLE_NAME: dataTable.tableName,
      },
      description: 'Step 5: FMP news for passing + GRACE stocks',
    });

    // Step 6: Sentiment Analyzer (Bedrock/Claude)
    const sentimentAnalyzer = new PythonFunction(this, 'SentimentAnalyzer', {
      functionName: 'stock-screener-sentiment-analyzer',
      entry: path.join(__dirname, '../lambdas/sentiment-analyzer'),
      index: 'handler.py',
      handler: 'handler',
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      timeout: cdk.Duration.minutes(15),
      memorySize: 256,
      environment: {
        BEDROCK_MODEL_ID: 'us.anthropic.claude-haiku-4-5-20251001-v1:0',
        RAW_DATA_BUCKET: rawDataBucket.bucketName,
        DATA_TABLE_NAME: dataTable.tableName,
      },
      description: 'Step 6: Bedrock/Claude sentiment analysis + competition assessment',
    });

    // Step 7: Score Calculator (+ DynamoDB persistence + Polygon descriptions)
    const scoreCalculator = new PythonFunction(this, 'ScoreCalculator', {
      functionName: 'stock-screener-score-calculator',
      entry: path.join(__dirname, '../lambdas/score-calculator'),
      index: 'handler.py',
      handler: 'handler',
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      timeout: cdk.Duration.minutes(10),
      memorySize: 128,
      environment: {
        FUNDAMENTAL_WEIGHT: '0.6',
        SENTIMENT_WEIGHT: '0.25',
        COMPETITION_WEIGHT: '0.15',
        DATA_TABLE_NAME: dataTable.tableName,
        RAW_DATA_BUCKET: rawDataBucket.bucketName,
        FMP_API_KEY_PARAM: '/stock-screener/fmp-api-key',
      },
      description: 'Step 7: Investability score + FMP profiles/prices + DynamoDB persistence',
    });

    // Step 8: Alert Checker (+ tracking lifecycle)
    const alertChecker = new PythonFunction(this, 'AlertChecker', {
      functionName: 'stock-screener-alert-checker',
      entry: path.join(__dirname, '../lambdas/alert-checker'),
      index: 'handler.py',
      handler: 'handler',
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      timeout: cdk.Duration.seconds(30),
      memorySize: 128,
      environment: {
        ALERT_SNS_TOPIC_ARN: alertTopic.topicArn,
        SENTIMENT_DROP_THRESHOLD: '-0.3',
        DATA_TABLE_NAME: dataTable.tableName,
        RAW_DATA_BUCKET: rawDataBucket.bucketName,
      },
      description: 'Step 8: Threshold monitoring + tracking lifecycle + SNS alerts',
    });

    // API Handler (REST — serves React dashboard)
    const apiHandler = new PythonFunction(this, 'ApiHandler', {
      functionName: 'stock-screener-api',
      entry: path.join(__dirname, '../lambdas/api'),
      index: 'handler.py',
      handler: 'handler',
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      timeout: cdk.Duration.seconds(15),
      memorySize: 128,
      environment: {
        DATA_TABLE_NAME: dataTable.tableName,
        RAW_DATA_BUCKET: rawDataBucket.bucketName,
      },
      description: 'REST API for the stock screener dashboard',
    });

    // Tag Discovery (monthly — finds missing XBRL tags for coverage gaps)
    const tagDiscovery = new PythonFunction(this, 'TagDiscovery', {
      functionName: 'stock-screener-tag-discovery',
      entry: path.join(__dirname, '../lambdas/tag-discovery'),
      index: 'handler.py',
      handler: 'handler',
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      timeout: cdk.Duration.minutes(10),
      memorySize: 512,
      environment: {
        RAW_DATA_BUCKET: rawDataBucket.bucketName,
        DISCOVERY_SAMPLE_SIZE: '50',
      },
      description: 'Monthly: Discover alternative XBRL tags for EDGAR coverage gaps',
    });

    // ==========================================
    // API GATEWAY
    // ==========================================
    const api = new apigateway.RestApi(this, 'StockScreenerApi', {
      restApiName: 'stock-screener-api',
      description: 'REST API for the stock screener dashboard',
      defaultCorsPreflightOptions: {
        allowOrigins: apigateway.Cors.ALL_ORIGINS,
        allowMethods: apigateway.Cors.ALL_METHODS,
        allowHeaders: ['Content-Type'],
      },
    });

    const lambdaIntegration = new apigateway.LambdaIntegration(apiHandler);

    const stocksResource = api.root.addResource('stocks');
    stocksResource.addMethod('GET', lambdaIntegration);

    const singleStockResource = stocksResource.addResource('{ticker}');
    singleStockResource.addMethod('GET', lambdaIntegration);

    const historyResource = singleStockResource.addResource('history');
    historyResource.addMethod('GET', lambdaIntegration);

    const pricesResource = singleStockResource.addResource('prices');
    pricesResource.addMethod('GET', lambdaIntegration);

    const newsResource = singleStockResource.addResource('news');
    newsResource.addMethod('GET', lambdaIntegration);

    const trackResource = singleStockResource.addResource('track');
    trackResource.addMethod('POST', lambdaIntegration);
    trackResource.addMethod('DELETE', lambdaIntegration);

    const pipelineResource = api.root.addResource('pipeline');
    const statusResource = pipelineResource.addResource('status');
    statusResource.addMethod('GET', lambdaIntegration);

    const industriesResource = api.root.addResource('industries');
    industriesResource.addMethod('GET', lambdaIntegration);

    const trackHistoryResource = api.root.addResource('track-history');
    trackHistoryResource.addMethod('GET', lambdaIntegration);

    const trackSummaryResource = api.root.addResource('track-summary');
    trackSummaryResource.addMethod('GET', lambdaIntegration);

    const portfolioResource = api.root.addResource('portfolio');
    portfolioResource.addMethod('GET', lambdaIntegration);

    const singlePortfolioResource = portfolioResource.addResource('{ticker}');
    singlePortfolioResource.addMethod('GET', lambdaIntegration);

    const portfolioBuyResource = singlePortfolioResource.addResource('buy');
    portfolioBuyResource.addMethod('POST', lambdaIntegration);

    const portfolioSellResource = singlePortfolioResource.addResource('sell');
    portfolioSellResource.addMethod('POST', lambdaIntegration);

    // ==========================================
    // PERMISSIONS
    // ==========================================

    // Step 1: SSM read (Polygon key for the stock-split list)
    fundamentalsFetcher.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['ssm:GetParameter'],
      resources: [`arn:aws:ssm:${this.region}:${this.account}:parameter/stock-screener/polygon-api-key`],
    }));
    fundamentalsFetcher.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['kms:Decrypt'],
      resources: ['*'],
      conditions: { StringEquals: { 'kms:ViaService': `ssm.${this.region}.amazonaws.com` } },
    }));
    // Step 0: SSM read (Polygon key for holiday calendar)
    marketGate.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['ssm:GetParameter'],
      resources: [`arn:aws:ssm:${this.region}:${this.account}:parameter/stock-screener/*`],
    }));
    marketGate.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['kms:Decrypt'],
      resources: ['*'],
      conditions: { StringEquals: { 'kms:ViaService': `ssm.${this.region}.amazonaws.com` } },
    }));

    // Step 1: S3 write
    rawDataBucket.grantWrite(fundamentalsFetcher);

    // Steps 2 & 4: S3 read/write (pipeline I/O) + DynamoDB write (industry medians)
    rawDataBucket.grantReadWrite(stockScreener);
    dataTable.grantWriteData(stockScreener);

    // Step 3: SSM read (Twelve Data key) + S3 read/write (pipeline I/O) + DynamoDB write (P/E medians)
    rawDataBucket.grantReadWrite(priceEnrichment);
    dataTable.grantReadWriteData(priceEnrichment);
    priceEnrichment.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['ssm:GetParameter'],
      resources: [`arn:aws:ssm:${this.region}:${this.account}:parameter/stock-screener/*`],
    }));
    priceEnrichment.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['kms:Decrypt'],
      resources: ['*'],
      conditions: { StringEquals: { 'kms:ViaService': `ssm.${this.region}.amazonaws.com` } },
    }));

    // Step 5: S3 read/write (news storage + pipeline I/O) + DynamoDB read (GRACE stocks)
    rawDataBucket.grantReadWrite(newsFetcher);
    dataTable.grantReadData(newsFetcher);
    newsFetcher.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['ssm:GetParameter'],
      resources: [`arn:aws:ssm:${this.region}:${this.account}:parameter/stock-screener/*`],
    }));
    newsFetcher.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['kms:Decrypt'],
      resources: ['*'],
      conditions: { StringEquals: { 'kms:ViaService': `ssm.${this.region}.amazonaws.com` } },
    }));

    // Step 6: Bedrock + S3 read/write (sentiment storage + pipeline I/O) + DynamoDB read (HHI scores)
    sentimentAnalyzer.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['bedrock:InvokeModel'],
      resources: ['*'],
    }));
    rawDataBucket.grantReadWrite(sentimentAnalyzer);
    dataTable.grantReadData(sentimentAnalyzer);

    // Steps 7 & 8: DynamoDB + S3 read/write (pipeline I/O)
    dataTable.grantReadWriteData(scoreCalculator);
    dataTable.grantReadWriteData(alertChecker);
    rawDataBucket.grantReadWrite(scoreCalculator);
    rawDataBucket.grantReadWrite(alertChecker);

    // Step 7: SSM read (Polygon key for company descriptions)
    scoreCalculator.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['ssm:GetParameter'],
      resources: [`arn:aws:ssm:${this.region}:${this.account}:parameter/stock-screener/*`],
    }));
    scoreCalculator.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['kms:Decrypt'],
      resources: ['*'],
      conditions: { StringEquals: { 'kms:ViaService': `ssm.${this.region}.amazonaws.com` } },
    }));

    // Step 8: SNS
    alertTopic.grantPublish(alertChecker);

    // API: DynamoDB read/write + S3 read (for news articles)
    dataTable.grantReadWriteData(apiHandler);
    rawDataBucket.grantRead(apiHandler);

    // Tag Discovery: S3 read/write (reads Step 1 output, writes discovered_tags.json)
    rawDataBucket.grantReadWrite(tagDiscovery);

    // ==========================================
    // STEP FUNCTIONS — 8-Step Pipeline
    // ==========================================

    const step0_marketGate = new tasks.LambdaInvoke(this, 'MarketGateCheck', {
      lambdaFunction: marketGate,
      comment: 'Step 0: Is the US market open today?',
      payloadResponseOnly: true,
      retryOnServiceExceptions: true,
    });

    const step1_fetchFundamentals = new tasks.LambdaInvoke(this, 'FetchFundamentals', {
      lambdaFunction: fundamentalsFetcher,
      comment: 'Step 1: EDGAR bulk fundamentals',
      payloadResponseOnly: true,
      retryOnServiceExceptions: true,
    });

    const step2_preScreen = new tasks.LambdaInvoke(this, 'PreScreen', {
      lambdaFunction: stockScreener,
      comment: 'Step 2: Pre-screen with EDGAR-only filters (D/E, QR, OpMargin)',
      payloadResponseOnly: true,
      retryOnServiceExceptions: true,
    });

    const step3_enrichPrices = new tasks.LambdaInvoke(this, 'EnrichPrices', {
      lambdaFunction: priceEnrichment,
      comment: 'Step 3: Twelve Data prices for all pre-screen passers',
      payloadResponseOnly: true,
      retryOnServiceExceptions: true,
    });

    const step4_fullScreen = new tasks.LambdaInvoke(this, 'FullScreen', {
      lambdaFunction: stockScreener,
      comment: 'Step 4: Compute fundamental score + apply soft filters',
      payloadResponseOnly: true,
      retryOnServiceExceptions: true,
    });

    const step5_fetchNews = new tasks.LambdaInvoke(this, 'FetchNews', {
      lambdaFunction: newsFetcher,
      comment: 'Step 5: News articles for final passers',
      payloadResponseOnly: true,
      retryOnServiceExceptions: true,
    });

    const step6_analyzeSentiment = new tasks.LambdaInvoke(this, 'AnalyzeSentiment', {
      lambdaFunction: sentimentAnalyzer,
      comment: 'Step 6: Bedrock/Claude sentiment per article',
      payloadResponseOnly: true,
      retryOnServiceExceptions: true,
    });

    const step7_calculateScores = new tasks.LambdaInvoke(this, 'CalculateScores', {
      lambdaFunction: scoreCalculator,
      comment: 'Step 7: Investability scores + DynamoDB',
      payloadResponseOnly: true,
      retryOnServiceExceptions: true,
    });

    const step8_checkAlerts = new tasks.LambdaInvoke(this, 'CheckAlerts', {
      lambdaFunction: alertChecker,
      comment: 'Step 8: Thresholds + tracking + alerts',
      payloadResponseOnly: true,
      retryOnServiceExceptions: true,
    });

    // Full pipeline: EDGAR → PreScreen → Enrich → FullScreen → News → Sentiment → Score → Alerts
    const fullPipeline = step1_fetchFundamentals
      .next(step2_preScreen)
      .next(step3_enrichPrices)
      .next(step4_fullScreen)
      .next(step5_fetchNews)
      .next(step6_analyzeSentiment)
      .next(step7_calculateScores)
      .next(step8_checkAlerts);

    // Skip terminal state for market-closed days (weekend/holiday).
    const marketClosed = new sfn.Succeed(this, 'MarketClosed', {
      comment: 'Market closed today (weekend/holiday) — pipeline skipped, no cost incurred',
    });

    // Step 0 gate → branch on market_open. Closed → skip; open → run full pipeline.
    const marketOpenChoice = new sfn.Choice(this, 'MarketOpen?')
      .when(sfn.Condition.booleanEquals('$.market_open', false), marketClosed)
      .otherwise(fullPipeline);

    // Chain: Gate → (Choice) → full pipeline OR skip
    const definition = step0_marketGate.next(marketOpenChoice);

    const stateMachine = new sfn.StateMachine(this, 'PipelineStateMachine', {
      stateMachineName: 'stock-screener-pipeline',
      definitionBody: sfn.DefinitionBody.fromChainable(definition),
      timeout: cdk.Duration.minutes(60),
      comment: 'Daily: MarketGate → EDGAR → PreScreen → Enrich → FullScreen → News → Sentiment → Score → Alerts',
    });

    // ==========================================
    // EVENTBRIDGE SCHEDULER — Daily Schedule
    // ==========================================
    // Scheduler (not an Events rule) because rules are UTC-only: 20:00 UTC is
    // 4 PM EDT but 3 PM EST, i.e. BEFORE the close for half the year, which let
    // Step 7 store partial bars. Scheduler takes an IANA timezone, so 5 PM ET
    // holds across DST. 5 PM leaves ~1h after the close for FMP's EOD bar to
    // settle; Step 7 itself starts ~12-15 minutes later.
    const dailyTriggerRole = new iam.Role(this, 'DailyTriggerRole', {
      assumedBy: new iam.ServicePrincipal('scheduler.amazonaws.com'),
    });
    stateMachine.grantStartExecution(dailyTriggerRole);

    // A missed run must not be silent: if Scheduler cannot start the pipeline
    // (after its bounded retries) it parks the event here, and the alarm below
    // emails the existing alerts topic. SQS + one alarm: effectively free.
    const scheduleDlq = new sqs.Queue(this, 'DailyScheduleDlq', {
      queueName: 'stock-screener-schedule-dlq',
      retentionPeriod: cdk.Duration.days(14),
      enforceSSL: true,
    });
    scheduleDlq.grantSendMessages(dailyTriggerRole);
    new cloudwatch.Alarm(this, 'DailyScheduleFailedAlarm', {
      alarmName: 'stock-screener-schedule-failed',
      alarmDescription: 'EventBridge Scheduler failed to start the daily pipeline (event landed in the DLQ)',
      metric: scheduleDlq.metricApproximateNumberOfMessagesVisible({ period: cdk.Duration.minutes(5) }),
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    }).addAlarmAction(new cloudwatchActions.SnsAction(alertTopic));

    // Step 3 makes ~2,700 rate-limited FMP calls (~680 s worst case, 900 s Lambda timeout).
    // Alert at 800 s so a slow FMP is seen before the timeout kills the run.
    new cloudwatch.Alarm(this, 'Step3DurationAlarm', {
      alarmName: 'stock-screener-step3-duration',
      alarmDescription: 'Step 3 (price enrichment) ran 800 s or longer; the Lambda timeout is 900 s',
      metric: priceEnrichment.metricDuration({ period: cdk.Duration.minutes(5), statistic: 'Maximum' }),
      threshold: 800000,
      evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    }).addAlarmAction(new cloudwatchActions.SnsAction(alertTopic));
    // A pipeline run that fails, times out or is aborted emails the alerts topic. Step 1 now raises
    // when SEC's filing index cannot be read (it never runs on a smaller universe), so a failed run
    // must not be silent.
    new cloudwatch.Alarm(this, 'PipelineFailedAlarm', {
      alarmName: 'stock-screener-pipeline-failed',
      alarmDescription: 'A stock-screener-pipeline execution failed, timed out or was aborted',
      metric: new cloudwatch.MathExpression({
        // FILL: Step Functions publishes these only when they occur; without it the sum has no
        // datapoint when one of them is absent and the alarm would never fire.
        expression: 'FILL(failed, 0) + FILL(timedOut, 0) + FILL(aborted, 0)',
        usingMetrics: {
          failed: stateMachine.metricFailed({ period: cdk.Duration.minutes(5), statistic: 'Sum' }),
          timedOut: stateMachine.metricTimedOut({ period: cdk.Duration.minutes(5), statistic: 'Sum' }),
          aborted: stateMachine.metricAborted({ period: cdk.Duration.minutes(5), statistic: 'Sum' }),
        },
        period: cdk.Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    }).addAlarmAction(new cloudwatchActions.SnsAction(alertTopic));

    // Step 1 builds ~4,600 companies from their own filings (rate-limited SEC calls, 538 s on
    // 2026-12-01); alert at 800 s so growth is seen before the 900 s timeout.
    new cloudwatch.Alarm(this, 'Step1DurationAlarm', {
      alarmName: 'stock-screener-step1-duration',
      alarmDescription: 'Step 1 (EDGAR fundamentals) ran 800 s or longer; the Lambda timeout is 900 s',
      metric: fundamentalsFetcher.metricDuration({ period: cdk.Duration.minutes(5), statistic: 'Maximum' }),
      threshold: 800000,
      evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    }).addAlarmAction(new cloudwatchActions.SnsAction(alertTopic));

    // The monthly job timed out silently from 2026-09 to 2026-12 (it caught its own errors and
    // returned success). It now raises, and an error or timeout emails the alerts topic.
    new cloudwatch.Alarm(this, 'TagDiscoveryFailedAlarm', {
      alarmName: 'stock-screener-tag-discovery-failed',
      alarmDescription: 'The monthly EDGAR tag-discovery Lambda failed or timed out',
      metric: tagDiscovery.metricErrors({ period: cdk.Duration.minutes(5), statistic: 'Sum' }),
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    }).addAlarmAction(new cloudwatchActions.SnsAction(alertTopic));

    new scheduler.CfnSchedule(this, 'DailySchedule', {
      name: 'stock-screener-daily-trigger',
      description: 'Triggers the pipeline weekdays at 5 PM America/New_York (DST-aware), after the 4 PM close',
      scheduleExpression: 'cron(0 17 ? * MON-FRI *)',
      scheduleExpressionTimezone: 'America/New_York',
      flexibleTimeWindow: { mode: 'OFF' },
      target: {
        arn: stateMachine.stateMachineArn,
        roleArn: dailyTriggerRole.roleArn,
        input: '{}',
        deadLetterConfig: { arn: scheduleDlq.queueArn },
        // Bounded retries: a transient StartExecution failure must not start a run hours late.
        retryPolicy: { maximumRetryAttempts: 2, maximumEventAgeInSeconds: 3600 },
      },
    });

    // Monthly tag discovery (1st of each month at 6 AM UTC)
    const monthlyDiscoveryRule = new events.Rule(this, 'MonthlyTagDiscovery', {
      ruleName: 'stock-screener-monthly-tag-discovery',
      schedule: events.Schedule.cron({
        minute: '0',
        hour: '6',
        day: '1',
        month: '*',
      }),
      description: 'Monthly: Discover missing XBRL tags for EDGAR coverage gaps',
    });

    monthlyDiscoveryRule.addTarget(new targets.LambdaFunction(tagDiscovery));

    // ==========================================
    // OUTPUTS
    // ==========================================
    new cdk.CfnOutput(this, 'RawDataBucketName', { value: rawDataBucket.bucketName });
    new cdk.CfnOutput(this, 'DataTableName', { value: dataTable.tableName });
    new cdk.CfnOutput(this, 'AlertTopicArn', { value: alertTopic.topicArn });
    new cdk.CfnOutput(this, 'StateMachineArn', { value: stateMachine.stateMachineArn });
    new cdk.CfnOutput(this, 'ApiUrl', { value: api.url });
  }
}
