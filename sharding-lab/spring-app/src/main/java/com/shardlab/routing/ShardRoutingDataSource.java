package com.shardlab.routing;

import org.springframework.jdbc.datasource.lookup.AbstractRoutingDataSource;

/**
 * determineCurrentLookupKey() が返す値（ShardContext に保存された shardId）によって、
 * 実際のクエリがどの物理 DataSource へ出るかが呼び出しごとに決まる。
 */
public class ShardRoutingDataSource extends AbstractRoutingDataSource {

    @Override
    protected Object determineCurrentLookupKey() {
        return ShardContext.get();
    }
}
