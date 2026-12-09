package com.shardlab;

import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.boot.context.properties.ConfigurationPropertiesScan;

@SpringBootApplication
@ConfigurationPropertiesScan
public class ShardingLabApplication {
    public static void main(String[] args) {
        SpringApplication.run(ShardingLabApplication.class, args);
    }
}
