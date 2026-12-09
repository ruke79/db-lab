package com.shardlab.config;

import com.shardlab.resilience.CircuitBreaker;
import com.shardlab.routing.ShardRoutingDataSource;
import com.zaxxer.hikari.HikariDataSource;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.jdbc.core.JdbcTemplate;

import javax.sql.DataSource;
import java.util.HashMap;
import java.util.Map;

@Configuration
public class ShardDataSourceConfig {

    private final ShardProperties shardProperties;

    public ShardDataSourceConfig(ShardProperties shardProperties) {
        this.shardProperties = shardProperties;
    }

    /**
     * 登録されたすべての物理シャードに対する DataSource を作る。
     *
     * ここに登録されたからトラフィックを受けるわけではない。実際にどのシャードがリングに
     * 参加するかは MigrationAwareRouter が migration_state.json を見て決める。
     * HikariCP は遅延接続なので、まだ起動していない shard4 があってもアプリは正常に立ち上がる。
     */
    @Bean
    public DataSource routingDataSource() {
        Map<Object, Object> targetDataSources = new HashMap<>();
        for (ShardProperties.ShardDef shard : shardProperties.shards()) {
            targetDataSources.put(shard.id(), buildDataSource(shard));
        }

        ShardRoutingDataSource routingDataSource = new ShardRoutingDataSource();
        routingDataSource.setTargetDataSources(targetDataSources);
        // ShardContext が設定されていない例外的な状況に備えた fallback
        routingDataSource.setDefaultTargetDataSource(
                targetDataSources.values().iterator().next());
        routingDataSource.afterPropertiesSet();
        return routingDataSource;
    }

    /**
     * サーキットブレーカはシャードごとに独立でなければならない。
     * 1 つのブレーカを共有すると、シャード 1 つの障害で全体が遮断される。
     */
    @Bean
    public CircuitBreaker.Registry circuitBreakerRegistry() {
        return new CircuitBreaker.Registry(5, 10_000L, 1);
    }

    @Bean
    public JdbcTemplate jdbcTemplate(DataSource routingDataSource) {
        return new JdbcTemplate(routingDataSource);
    }

    private DataSource buildDataSource(ShardProperties.ShardDef shard) {
        HikariDataSource ds = new HikariDataSource();
        ds.setJdbcUrl(shard.url());
        ds.setUsername(shard.username());
        ds.setPassword(shard.password());
        ds.setPoolName("pool-" + shard.id());
        ds.setMaximumPoolSize(10);
        // リシャーディング前の shard4 のように、まだ無いシャードでアプリの起動が止まらないように
        ds.setInitializationFailTimeout(-1);
        // タイムアウトが長いと、止まったシャードでワーカスレッドが長く縛られ障害が伝播する
        ds.setConnectionTimeout(3_000L);
        ds.setValidationTimeout(2_000L);
        return ds;
    }
}
